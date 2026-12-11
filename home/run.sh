#!/bin/bash
# Сборка телепрограммы Knopka на домашнем сервере (копия шага из .github/workflows/epg.yml).
# Код берётся из GitHub (stereo181/knopka-epg) при каждом запуске; результат — /srv/epg/current (nginx, Cloudflare Tunnel).
set -u
exec 9>/run/knopka-epg.lock; flock -n 9 || { echo "уже идёт"; exit 0; }
W=/opt/knopka-epg; R=$W/repo; cd $W || exit 1
[ -d $R/.git ] && git -C $R pull -q --ff-only || git clone -q https://github.com/stereo181/knopka-epg.git $R
cd $W
curl -fsSL --retry 3 -m 900 -o iptvx.xml.gz https://iptvx.one/epg/epg.xml.gz || curl -fsSL --retry 3 -m 900 -o iptvx.xml.gz https://raw.githubusercontent.com/Lorax121/epg_v2/main/data/EPG_LITE.xml.gz
S=https://epgshare01.online/epgshare01
rm -rf out.new
EPG_LIMIT_MB=${EPG_LIMIT_MB:-20000} python3 $R/build.py out.new iptvx@iptvx.xml.gz =only4@http://1lot.tv/epg/epg.xml lorax@https://raw.githubusercontent.com/Lorax121/epg_v2/main/data/epg.xml.gz uk@$S/epg_ripper_UK1.xml.gz pl@$S/epg_ripper_PL1.xml.gz de@$S/epg_ripper_DE1.xml.gz nl@$S/epg_ripper_NL1.xml.gz taptv@http://taptv.space/epg.xml.gz =online@http://epg.online/epg.xml.gz '~team@https://epg.team/7.1.xml.tar.gz' --aliases $R/aliases.txt --hist hist.json.gz || { echo "сборка упала — оставляю прошлую"; exit 1; }
[ -s out.new/index.json ] || { echo "пустой index.json — оставляю прошлую"; exit 1; }
# атомарная смена: current -> новая папка, старую удаляем
D=/srv/epg/b$(date +%s); mv out.new $D
ln -sfn $D /srv/epg/current.tmp && mv -T /srv/epg/current.tmp /srv/epg/current
for o in /srv/epg/b*; do [ "$o" = "$D" ] || rm -rf "$o"; done
du -sh $D; date -u +%FT%TZ > /srv/epg/last-ok.txt
