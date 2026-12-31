"""Knopka EPG: большие XMLTV -> маленькие JSON по каналам (для телевизоров LG/Samsung и MSX).

Вход: один или несколько XMLTV (.xml / .xml.gz), по ссылке или файлу. Первый — главный (его id совпадают
с tvg-id плейлистов вида iptvx.one); у следующих id, уже занятые предыдущими, получают приставку «<n>~».
Источник с «=» впереди (=ссылка) — с теми же id, что у главного (например, программа провайдера на базе iptvx):
его каналы не получают приставку, а заменяют канал главного, если программа у них полнее.
Метка источника: «метка@ссылка» (например, uk@https://…) — на неё ссылается aliases.txt.
--aliases файл: свои соответствия «id:<tvg-id> = метка:<id>» (копия программы под tvg-id плейлиста)
и «name:<название> = метка:<id>» (лишнее название в index.json) — для каналов, которые в источниках названы иначе.
Выход (папка out/):
  index.json           — {"at": unix, "ch": [[название, id], ...]}  (только каналы, у которых есть программа;
                         каналы с описаниями идут раньше — при одинаковом названии приложение берёт первый)
  epg/<id>.json        — {"epg_data": [{"name", "time", "time_to", "descr"?, "img"?}, ...]}  (формат epg.ott-play.com)
Окно: 8 дней назад … 4 дня вперёд (архив у провайдеров 7–14 дней). Описание: жанр · текст, до 400 знаков;
у передач старше 2 суток описаний нет — так сайт укладывается в 1 ГБ Pages.
Источник с «~» впереди (~метка@ссылка) — только донор прошлых дней: его каналы в выдачу не попадают, если канал
с тем же названием уже есть, а прошлые передачи дополняют такие каналы.
Прошлые дни копятся: --hist файл (hist.json.gz, в Actions хранится в кэше) — прошедшие передачи прошлых сборок.
Пробелы до первой передачи канала заполняются из истории, из других источников с тем же id («=») и с тем же названием.
"""
import gzip, json, os, re, shutil, sys, tarfile, tempfile, time, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

BACK, FWD = 8 * 86400, 2 * 86400 + 6 * 3600   # вперёд хватает 2 дней (Паша, 2026-12-11); +6 ч — до следующей сборки

def open_src(src):
    """Поток XML. Ссылку сначала скачиваем во временный файл: распакованный XMLTV в память не кладём."""
    path, tmp = src, False
    if re.match(r'https?://', src):
        req = urllib.request.Request(src, headers={'User-Agent': 'Mozilla/5.0 (KnopkaEPG)'})
        fd, path = tempfile.mkstemp(suffix='.xmltv')
        tmp = True
        try:
            with os.fdopen(fd, 'wb') as f, urllib.request.urlopen(req, timeout=600) as r:
                shutil.copyfileobj(r, f, 1 << 20)
        except Exception:
            os.unlink(path)
            raise
    try:
        if tarfile.is_tarfile(path):   # epg.team отдаёт .xml.tar.gz — берём первый файл архива
            t = tarfile.open(path, 'r:*')
            for m in t:
                if m.isfile():
                    return t.extractfile(m)
        f = open(path, 'rb')
    finally:
        # временный файл удаляем сразу: открытый файл читается и после удаления (Linux),
        # иначе каждая сборка оставляла в /tmp сотни МБ и диск сервера заполнился (2026-12-17)
        if tmp and os.name != 'nt':
            os.unlink(path)
    gz = f.read(2) == b'\x1f\x8b'
    f.seek(0)
    return gzip.GzipFile(fileobj=f) if gz else f

def ts(s):
    s = s.strip()
    m = re.match(r'(\d{14})\s*([+-]\d{4})?', s)
    if not m:
        return None
    dt = datetime.strptime(m.group(1), '%Y%m%d%H%M%S')
    off = m.group(2) or '+0000'
    sign = 1 if off[0] == '+' else -1
    secs = sign * (int(off[1:3]) * 3600 + int(off[3:5]) * 60)
    return int((dt - datetime(1970, 1, 1)).total_seconds()) - secs

def safe(id_):
    # имя файла: id как есть, только без / \ и управляющих символов
    return re.sub(r'[\\/\x00-\x1f?#%]', '_', id_)

def nname(n):   # название для сравнения каналов разных источников: без регистра, «HD» и знаков
    n = re.sub(r'\b(hd|fhd|uhd|4k|sd|hevc)\b', '', n.lower())
    return re.sub(r'[\W_]+', '', n)

def fill(rows, donor, now, lo):
    """Дополнить прошлое канала передачами донора, которые закончились до первой передачи канала."""
    first = min(rows) if rows else now
    n = 0
    for s, r in donor.items():
        if s >= lo and r['time_to'] <= min(first + 60, now) and s not in rows:
            rows[s] = r; n += 1
    return n

def main(out, srcs, aliases=None, hist=None):
    now = int(time.time())
    donorOnly = set()   # id каналов из источников «~»
    names, progs, owner = {}, {}, {}   # owner: id -> номер источника
    icons = {}   # id -> логотип канала из источника (<icon> у <channel>): у плейлистов без tvg-logo (TapTV) значки берутся отсюда
    byTag = {}   # метка -> {id в источнике: id в выдаче}
    alts = []   # каналы источников «=»: [{id: {start: row}}]
    for si, src in enumerate(srcs):
        mine = {}   # id в этом источнике -> id в выдаче
        same = src.startswith('=')
        donor = src.startswith('~')
        src = src.lstrip('=~')
        m = re.match(r'^(\w+)@(.+)$', src)
        tag, src = (m.group(1), m.group(2)) if m else ('', src)
        alt = {}
        if tag:
            byTag[tag] = mine
        if same:
            alts.append(alt)
        def oid(cid):
            if same:
                mine[cid] = cid
                return cid
            if cid not in mine:
                mine[cid] = cid if owner.get(cid, si) == si and not donor else '%d~%s' % (si, cid)
                owner.setdefault(mine[cid], si)
                if donor:
                    donorOnly.add(mine[cid])
            return mine[cid]
        try:
            stream = open_src(src)
            n0 = len(progs) + len(alt)
            for ev, el in ET.iterparse(stream, events=('end',)):
                if el.tag == 'channel':
                    cid = el.get('id')
                    if cid:
                        ic = el.find('icon')
                        if ic is not None and re.match(r'https?://', ic.get('src') or ''):
                            icons.setdefault(oid(cid), ic.get('src'))
                        lst = names.setdefault(oid(cid), [])
                        for dn in el.findall('display-name'):
                            if dn.text and dn.text.strip() not in lst:
                                lst.append(dn.text.strip())
                    el.clear()
                elif el.tag == 'programme':
                    cid, s, e = el.get('channel'), ts(el.get('start', '')), ts(el.get('stop', ''))
                    if cid and s and e and e > now - BACK and s < now + FWD:
                        t = el.findtext('title') or ''
                        d = (el.findtext('desc') or '').strip()
                        cat = [c.text.strip() for c in el.findall('category') if c.text and c.text.strip()]
                        t = re.sub(r'\s*┊\s*', ' · ', t.replace('⋗', '')).strip()   # служебные значки iptvx.one
                        row = {'name': t, 'time': s, 'time_to': e}
                        if cat and d and cat[0].lower() not in d[:80].lower():
                            d = ', '.join(cat[:2]) + ' · ' + d
                        if d:
                            row['descr'] = (d[:399] + "…" if len(d) > 400 else d)
                        ic = el.find('icon')
                        if ic is not None and re.match(r'https?://', ic.get('src') or ''):
                            row['img'] = ic.get('src')
                        rows = (alt if same else progs).setdefault(oid(cid), {})
                        if s not in rows:   # тот же старт из другого источника не дублируем
                            rows[s] = row
                    el.clear()
            print('source', si, re.sub(r'\?.*', '', src), 'channels +%d' % (len(progs) + len(alt) - n0))
        except Exception as ex:   # один источник упал — остальные всё равно выкладываем
            print('source', si, 'FAILED', ex)
    def score(rows):   # сколько из ближайших суток покрыто программой, затем — сколько передач с описанием
        cov = sum(max(0, min(r['time_to'], now + 86400) - max(r['time'], now)) for r in rows.values())
        return (min(cov, 86400) // 3600, sum(1 for r in rows.values() if 'descr' in r))
    for alt in alts:
        for cid, rows in alt.items():
            if cid not in progs or score(rows) > score(progs[cid]):
                progs[cid] = rows
                owner[cid] = 0
    # «use:<id> = метка:<id>» в aliases.txt: у канала в общих источниках чужая сетка — берём её целиком из указанного
    for line in open(aliases, encoding='utf-8') if aliases else []:
        m = re.match(r'^use:(.+?)\s+=\s+(\w+):(.+)$', line.strip())
        good = progs.get(byTag.get(m.group(2), {}).get(m.group(3))) if m else None
        if not good or max(r['time_to'] for r in good.values()) < now + 3 * 3600:
            continue   # источник не скачался или кончился — остаётся прежняя сетка
        first = min(good)
        for cid in progs:   # и копии того же канала из других источников («7~id»)
            if cid not in donorOnly and re.sub(r'^\d+~', '', cid) == m.group(1):
                progs[cid] = {k: r for k, r in progs[cid].items() if r['time_to'] <= first}
                progs[cid].update(good)
                print('use', cid, '<-', m.group(3), len(good))
    # прошлые дни: история прошлых сборок, те же id у источников «=», те же названия у других источников
    lo = now - BACK
    old = {}
    if hist and os.path.exists(hist):
        try:
            with gzip.open(hist, 'rt', encoding='utf-8') as f:
                old = json.load(f)
        except Exception as ex:
            print('hist FAILED', ex)
    byName = {}
    for cid in progs:
        for n in names.get(cid) or [cid]:
            byName.setdefault(nname(n), []).append(cid)
    nh = na_ = nn = 0
    for cid, rows in progs.items():
        if cid in donorOnly:
            continue
        nh += fill(rows, {r['time']: r for r in old.get(cid, [])}, now, lo)
        for alt in alts:
            if cid in alt and alt[cid] is not rows:
                na_ += fill(rows, alt[cid], now, lo)
        seen = {cid}
        for n in names.get(cid) or []:
            for other in byName.get(nname(n), []):
                if other not in seen:
                    seen.add(other)
                    nn += fill(rows, progs[other], now, lo)
    print('past filled: hist %d, same id %d, same name %d' % (nh, na_, nn))
    # доноры «~»: в выдачу только каналы, которых больше ни у кого нет
    for cid in list(donorOnly):
        if cid in progs and any(o not in donorOnly for n in names.get(cid) or [] for o in byName.get(nname(n), [])):
            del progs[cid]
    if not progs:
        sys.exit('no programmes')
    extra, na = [], 0   # свои соответствия
    for line in open(aliases, encoding='utf-8') if aliases else []:
        m = re.match(r'^(id|name):(.+?)\s+=\s+(\w+):(.+)$', line.strip())
        if not m:
            continue
        kind, alias, tag, sid = m.groups()
        cid = byTag.get(tag, {}).get(sid)
        if not cid or cid not in progs or alias == cid:
            continue
        if kind == 'name':
            extra.append([alias, safe(cid)]); na += 1
        elif alias not in progs or score(progs[alias])[0] < score(progs[cid])[0]:
            progs[alias] = progs[cid]; names.setdefault(alias, []); owner[alias] = 0; na += 1
    print('aliases', na)
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, 'epg'))
    chans, total, logos, newHist, items = [], 0, {}, {}, []
    old2 = now - 2 * 86400   # старые дни — без описаний и картинок
    for cid, rows in progs.items():
        if re.match(r'(\d+~)?no_?epg', cid, re.I):
            continue   # заглушки «нет программы» (no_epg, no_epg_sport…): у сотен каналов одна и та же чужая программа
        lst = [rows[k] for k in sorted(rows) if rows[k]['time_to'] > now - BACK]
        if not lst:
            continue
        lst = [{k: v for k, v in r.items() if k in ('name', 'time', 'time_to')} if r['time_to'] < old2 else r for r in lst]
        newHist[cid] = [{'name': r['name'], 'time': r['time'], 'time_to': r['time_to']} for r in lst if r['time_to'] <= now]
        sz = [len(json.dumps(r, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) + 1 for r in lst]
        items.append((cid, lst, sz))
    # предел Pages — 1 ГБ: если не влезаем, сначала укорачиваем прошлое у каналов не главных источников, потом у всех
    limit = int(os.environ.get('EPG_LIMIT_MB', '900')) << 20
    cut = {cid: now - BACK for cid, _, _ in items}
    def size():
        return sum(s for cid, lst, sz in items for r, s in zip(lst, sz) if r['time_to'] > cut[cid])
    tot = size()
    if tot > limit:
        for cid, _, _ in items:
            if owner.get(cid, 0) > 0:
                cut[cid] = old2
        tot = size()
    days = 7
    while tot > limit and days >= 2:
        for cid in cut:
            cut[cid] = max(cut[cid], now - days * 86400) if owner.get(cid, 0) > 0 else now - days * 86400
        tot = size(); days -= 1
    print('size %d MB' % (tot >> 20), 'back days main', round((now - min(cut.values() or [now])) / 86400, 1))
    for cid, lst, sz in items:
        lst = [r for r in lst if r['time_to'] > cut[cid]]
        if not lst:
            continue
        fn = safe(cid)
        if cid in icons:
            logos[fn] = icons[cid]
        with open(os.path.join(out, 'epg', fn + '.json'), 'w', encoding='utf-8') as f:
            json.dump({'epg_data': lst}, f, ensure_ascii=False, separators=(',', ':'))
        q = sum(1 for r in lst if 'descr' in r) / len(lst)
        chans.append((owner.get(cid, 0) > 0, -round(q, 1), fn, names.get(cid) or [cid]))
        total += len(lst)
    # при одинаковом названии побеждает первый в списке: у кого больше описаний, при равенстве — главный источник
    chans.sort(key=lambda c: (c[1], c[0]))
    index = extra + [[n, fn] for _, _, fn, ns in chans for n in ns]
    with open(os.path.join(out, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump({'at': now, 'ch': index}, f, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(out, 'logos.json'), 'w', encoding='utf-8') as f:   # id -> логотип канала
        json.dump(logos, f, ensure_ascii=False, separators=(',', ':'))
    open(os.path.join(out, '.nojekyll'), 'w').close()
    print('channels', len(chans), 'programmes', total)
    if hist:
        with gzip.open(hist, 'wt', encoding='utf-8') as f:
            json.dump(newHist, f, ensure_ascii=False, separators=(',', ':'))
        print('hist saved', len(newHist), os.path.getsize(hist))

if __name__ == '__main__':
    a = sys.argv[1:]
    al = hi = None
    if '--aliases' in a:
        i = a.index('--aliases'); al = a[i + 1]; del a[i:i + 2]
    if '--hist' in a:
        i = a.index('--hist'); hi = a[i + 1]; del a[i:i + 2]
    main(a[0], a[1:], al, hi)
