import re, collections
p="work/live_recovery.log"
t=open(p,errors="ignore").read()
lines=t.splitlines()
print("lines",len(lines))
for pat in ["Failed to start usb driver","Failed to read","Unable to mount","E:","decrypt","Decrypted","MTP","mtp","update_engine","kInstallDeviceOpenError","Cannot add partition","Failed to mount","error","Error"]:
    c=t.lower().count(pat.lower())
    if c: print(pat,c)
print("\n--- E: lines ---")
for l in lines:
    if l.strip().startswith("E:") or "E:[" in l:
        print(l[:250])
print("\n--- decrypt/data lines ---")
for l in lines:
    if any(k in l.lower() for k in ["decrypt","/data","spblob","user 0"]):
        print(l[:250])
print("\n--- last 40 ---")
for l in lines[-40:]: print(l[:250])
