import os, subprocess, zipfile, stat, time
REPO = r"C:\Projects\Kiosk"
OUT = os.path.join(REPO, "kiosk-full-%s.zip" % time.strftime("%Y%m%d"))

# tracked files
files = subprocess.check_output(["git","-C",REPO,"ls-files"], text=True).splitlines()

# exec bit from git mode (100755 => executable)
stage = subprocess.check_output(["git","-C",REPO,"ls-files","-s"], text=True)
exec_set = set()
for line in stage.splitlines():
    p = line.split(None, 3)
    if len(p) == 4 and p[0].endswith("755"):
        exec_set.add(p[3].strip())

z = zipfile.ZipFile(OUT, "w", compression=zipfile.ZIP_DEFLATED)
n = exe = skip = 0
for rel in files:
    if not rel.strip():
        continue
    if rel.endswith(".zip"):      # avoid self-nesting old zips
        skip += 1; continue
    full = os.path.join(REPO, rel.replace("/", os.sep))
    if not os.path.exists(full):
        continue
    arc = "kiosk-control/" + rel
    zi = zipfile.ZipInfo(arc, date_time=time.localtime(os.stat(full).st_mtime)[:6])
    if rel in exec_set:
        zi.external_attr |= 0o755 << 16
        exe += 1
    with open(full, "rb") as fh:
        z.writestr(zi, fh.read())
    n += 1
z.close()
print(f"wrote {OUT} | entries={n} executables={exe} skipped_zips={skip}")
