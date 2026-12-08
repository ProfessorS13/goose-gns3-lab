"""Roles and immutable AC-5 identities of the two NPS lab topologies."""

import background_node as bg
from ovs_profiles import NPS_SWITCHES

DEVICE_ELF = "c12b6aeff6946f53036a451adf32ea387ae88d04c94a465a8530da6bcec4c640"
DEVICE_IMAGE = "sha256:33251db4e5e870da933ef10b51d8ff560273794b99fac32355acc7e991d9292c"
DEVICE_NAMES = ("kc-01", "uso-01", "uso-02", "uso-03")
STREAMS = {"kc01.commands": 6, "kc01.process": 1}
DESCRIPTORS = {
    "cascade": (
        bg.CASCADE,
        "ed2c34d41cff8a2f8a85cf349c19112a931c398253210a61e49398f7995c79f9",
        {"OVS": ("uso1", "uso2", "transit_near"), "OVS-far": ("kc", "uso3", "transit_far")},
    ),
    "star": (
        bg.STAR,
        "f9c3075db7e2005c96081b71eddacf2c4b80811bc0083bd120a9d92b99abb1d8",
        {"OVS": ("uso1", "uso2", "uso3", "kc")},
    ),
}


def ports_for(topology):
    project, _, layout = DESCRIPTORS[topology]
    roles = {}
    for switch, names in layout.items():
        bridge, taps = NPS_SWITCHES[project][switch]
        roles.update({n: (bridge, t) for n, t in zip(names, taps, strict=True)})
    _, bridge, tap = bg.PORTS[project]
    roles["bg"] = (bridge, tap)
    return roles
