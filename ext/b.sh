#!/bin/bash
set -e
BASE="$HOME/browsers"
mkdir -p "$BASE" "$HOME/ext-updater"
cd /tmp
wget -q https://goma-works.github.io/grimeage2-guide/ext/version.json -O version.json
ZIP=$(python3 -c "import json;print(json.load(open('version.json'))['zipUrl'])")
wget -q "$ZIP" -O control.zip
wget -q https://goma-works.github.io/grimeage2-guide/ext/grimeage-shot-uploader.zip -O shot.zip
wget -q https://goma-works.github.io/grimeage2-guide/ext/updater.py -O "$HOME/ext-updater/updater.py"
for i in 1 2 3 4 5 6 7; do
  mkdir -p "$BASE/Sub$i/profile" "$BASE/Sub$i/grimeage-control" "$BASE/Sub$i/shot-uploader"
  python3 - "$i" <<'PY'
import zipfile,sys,os
i=sys.argv[1]; base=os.path.expanduser(f"~/browsers/Sub{i}")
zipfile.ZipFile("/tmp/control.zip").extractall(base+"/grimeage-control")
z=zipfile.ZipFile("/tmp/shot.zip")
for n in z.namelist():
    if n.startswith("screen-capture-ext/") and not n.endswith("/"):
        out=base+"/shot-uploader/"+n.split("/",1)[1]
        open(out,"wb").write(z.read(n))
PY
  cat > "$BASE/Sub$i/run.sh" <<EOS
#!/bin/bash
exec google-chrome --user-data-dir="$BASE/Sub$i/profile" --load-extension="$BASE/Sub$i/grimeage-control,$BASE/Sub$i/shot-uploader" --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --intensive-wake-up-throttling-policy=disabled --no-first-run --disable-dev-shm-usage "\$@"
EOS
  chmod +x "$BASE/Sub$i/run.sh"
done
cat > "$HOME/ext-updater/updater_config.json" <<'JSON'
{"intervalSec":600,"relayKeyFile":"/home/sub/relay-key.txt","relayUrl":"http://100.64.4.39:8765","targets":[{"char":"chorus","dir":"/home/sub/browsers/Sub1/grimeage-control"},{"char":"nike","dir":"/home/sub/browsers/Sub2/grimeage-control"},{"char":"erato","dir":"/home/sub/browsers/Sub3/grimeage-control"},{"char":"techne","dir":"/home/sub/browsers/Sub4/grimeage-control"},{"char":"panacea","dir":"/home/sub/browsers/Sub5/grimeage-control"},{"char":"","dir":"/home/sub/browsers/Sub6/grimeage-control"},{"char":"","dir":"/home/sub/browsers/Sub7/grimeage-control"}],"versionUrl":"https://goma-works.github.io/grimeage2-guide/ext/version.json"}
JSON
ls "$BASE"
for i in 1 2 3 4 5 6 7; do echo "Sub$i $(grep -m1 version $BASE/Sub$i/grimeage-control/manifest.json)"; done
echo DONE
