import sounddevice as sd
outs, ins = {}, {}
for i,d in enumerate(sd.query_devices()):
    name=d["name"]
    if d["max_output_channels"]>0 and "mapper" not in name.lower() and "primary" not in name.lower():
        key=name.split("(")[0].strip()
        outs.setdefault(key, name)
    if d["max_input_channels"]>0 and "mapper" not in name.lower() and "primary" not in name.lower():
        key=name.split("(")[0].strip()
        ins.setdefault(key, name)
print("OUTS")
for k,v in outs.items(): print(" ", v)
print("INS")
for k,v in ins.items(): print(" ", v)
