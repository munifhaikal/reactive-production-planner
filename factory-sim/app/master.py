"""Static master data for Kenari Electronics (fictional). Times in minutes, days are working days."""
STATIONS = {  # id: (name, capacity minutes per day, setup minutes per run when product changes)
    "S1": ("SMT print and place", 480, 20), "S2": ("Reflow and AOI", 480, 15), "S3": ("Manual insertion", 720, 10),
    "S4": ("Wave solder", 480, 25), "S5": ("Test (ICT/FCT)", 720, 10), "S6": ("Final assembly and pack", 720, 10)}
OT_MAX_MIN = 120          # extra minutes per station per day
OT_COST_PER_MIN = 3.0     # RM
HOLD_RATE = 0.0005        # holding cost per RM of stock value per day
EXPEDITE_PREMIUM = 1.5    # price factor for expedited (air) purchase
EXPEDITE_LEAD = 2         # working days

# product: (name, {station: minutes per unit}, [(material, qty per unit, consumed at station)])
PRODUCTS = {
    "SA700": ("SMT sub-assembly", {"S1": .35, "S2": .45}, [("PCB-A", 1, "S1"), ("IC-MCU1", 1, "S1"), ("CAP-KIT", 1, "S1"), ("RES-KIT", 1, "S1"), ("SOLDER-PASTE", .01, "S1")]),
    "SB100": ("Sensor board", {"S1": .4, "S2": .5, "S5": .5}, [("PCB-B", 1, "S1"), ("IC-SENS", 1, "S1"), ("IC-MCU1", 1, "S1"), ("CAP-KIT", 1, "S1"), ("RES-KIT", 1, "S1"), ("SOLDER-PASTE", .01, "S1"), ("LABEL", 1, "S5")]),
    "LD200": ("LED driver", {"S1": .45, "S2": .55, "S5": .6, "S6": .4}, [("PCB-C", 1, "S1"), ("IC-PWR", 1, "S1"), ("LED-STR", 2, "S1"), ("CAP-KIT", 1, "S1"), ("RES-KIT", 1, "S1"), ("SOLDER-PASTE", .01, "S1"), ("ENCL-S", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-S", 1, "S6")]),
    "GW300": ("IoT gateway", {"S1": .6, "S2": .7, "S3": .8, "S4": .5, "S5": 1.0, "S6": .6}, [("PCB-D", 1, "S1"), ("IC-MCU2", 1, "S1"), ("IC-WIFI", 1, "S1"), ("CAP-KIT", 1, "S1"), ("RES-KIT", 1, "S1"), ("SOLDER-PASTE", .01, "S1"), ("CONN-A", 2, "S3"), ("HEATSINK", 1, "S3"), ("SOLDER-BAR", .02, "S4"), ("ENCL-M", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-S", 1, "S6")]),
    "MC310": ("Motor controller", {"S1": .5, "S2": .6, "S3": .6, "S4": .4, "S5": .9, "S6": .5}, [("PCB-E", 1, "S1"), ("IC-MCU2", 1, "S1"), ("IC-PWR", 2, "S1"), ("CAP-KIT", 1, "S1"), ("RES-KIT", 1, "S1"), ("SOLDER-PASTE", .01, "S1"), ("CONN-B", 2, "S3"), ("XFMR-S", 1, "S3"), ("SOLDER-BAR", .02, "S4"), ("ENCL-M", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-S", 1, "S6")]),
    "PM400": ("Power module", {"S3": .9, "S4": .5, "S5": .7, "S6": .5}, [("PCB-F", 1, "S3"), ("XFMR-L", 1, "S3"), ("CAP-KIT", 1, "S3"), ("CONN-B", 1, "S3"), ("HEATSINK", 1, "S3"), ("SOLDER-BAR", .02, "S4"), ("ENCL-L", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-L", 1, "S6")]),
    "RC500": ("Relay controller", {"S4": .4, "S5": .6, "S6": .4}, [("PCB-G", 1, "S4"), ("RELAY-12V", 4, "S4"), ("SOLDER-BAR", .02, "S4"), ("ENCL-S", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-S", 1, "S6")]),
    "PS510": ("Power supply", {"S3": .7, "S4": .45, "S5": .8, "S6": .5}, [("PCB-H", 1, "S3"), ("XFMR-L", 1, "S3"), ("CONN-A", 1, "S3"), ("CABLE-A", 1, "S3"), ("SOLDER-BAR", .02, "S4"), ("ENCL-L", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-L", 1, "S6")]),
    "CB800": ("Test box", {"S5": .5, "S6": .6}, [("PCB-I", 1, "S5"), ("CABLE-A", 2, "S6"), ("ENCL-M", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-S", 1, "S6")]),
    "SM900": ("Smart meter", {"S1": .5, "S2": .65, "S5": .9, "S6": .5}, [("PCB-J", 1, "S1"), ("IC-MCU1", 1, "S1"), ("IC-WIFI", 1, "S1"), ("CAP-KIT", 1, "S1"), ("RES-KIT", 1, "S1"), ("SOLDER-PASTE", .01, "S1"), ("DISPLAY", 1, "S6"), ("ENCL-S", 1, "S6"), ("LABEL", 1, "S6"), ("CARTON-S", 1, "S6")]),
}
# material: (name, unit cost RM, [(supplier, lead working days, MOQ, order multiple, price factor)])
LOC, OVS = "KLTRADE", "PACIFIC-ASIA"
MATERIALS = {}
def _m(i, name, cost, ovs=True, loc=True, ovs_lead=10, moq=1000):
    opts = []
    if loc: opts.append(("KLTRADE", 3, 100, 100, 1.2))
    if ovs: opts.append(("PACIFIC-ASIA", ovs_lead, moq, 500, 1.0))
    MATERIALS[i] = (name, cost, opts)
for k, c in zip("ABCDEFGHIJ", (4.2, 3.8, 5.1, 9.5, 8.0, 12.0, 6.5, 7.2, 3.0, 4.6)):
    _m(f"PCB-{k}", f"PCB type {k}", c, ovs_lead=10, moq=500 if k in "FGHI" else 1000)
_m("IC-MCU1", "Microcontroller 32-bit", 6.8, ovs_lead=12); _m("IC-MCU2", "Microcontroller dual core", 11.0, ovs_lead=12)
_m("IC-PWR", "Power management IC", 3.4, ovs_lead=10); _m("IC-SENS", "Sensor IC", 4.9, ovs_lead=10)
_m("IC-WIFI", "WiFi module", 14.5, loc=False, ovs_lead=15, moq=500); _m("IC-WIFI2", "WiFi module v2 (replacement)", 15.5, loc=False, ovs_lead=15, moq=500)
_m("CAP-KIT", "Capacitor kit", 1.1, ovs_lead=8, moq=3000); _m("RES-KIT", "Resistor kit", 0.8, ovs_lead=8, moq=3000)
_m("LED-STR", "LED strip", 1.9, ovs_lead=9); _m("CONN-A", "Connector A", 0.9, ovs_lead=8, moq=2000); _m("CONN-B", "Connector B", 1.3, ovs_lead=8, moq=2000)
_m("RELAY-12V", "Relay 12V", 2.7, ovs_lead=10, moq=2000); _m("XFMR-S", "Transformer small", 5.5, ovs_lead=12); _m("XFMR-L", "Transformer large", 9.0, ovs_lead=12)
_m("HEATSINK", "Heatsink", 2.2, ovs_lead=9); _m("ENCL-S", "Enclosure S", 3.1, ovs_lead=8); _m("ENCL-M", "Enclosure M", 4.4, ovs_lead=8)
_m("ENCL-L", "Enclosure L", 6.0, ovs_lead=8); _m("CABLE-A", "Cable assembly A", 2.4, ovs_lead=7); _m("DISPLAY", "LCD display", 7.5, loc=False, ovs_lead=14, moq=500)
_m("LABEL", "Product label", 0.1, ovs=False); _m("CARTON-S", "Carton S", 0.7, ovs=False); _m("CARTON-L", "Carton L", 1.2, ovs=False)
_m("SOLDER-PASTE", "Solder paste (per unit of board)", 90.0, ovs=False); _m("SOLDER-BAR", "Solder bar (kg)", 60.0, ovs=False)
SUPPLIERS = {"KLTRADE": "KL Trade Components Sdn Bhd (local distributor)", "PACIFIC-ASIA": "Pacific Asia Components Ltd (overseas)"}
