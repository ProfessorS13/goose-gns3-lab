import copy
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import live_contract
from run_artifact import evidence, render_run, validate_run
from run_transport import analyze_transport, ROLES, STREAMS

NS = 10**9
START = 100 * NS
END = START + 2 * NS
TAIL = NS // 5
DEVICE = "c12b6aeff6946f53036a451adf32ea387ae88d04c94a465a8530da6bcec4c640"
BINARY = "c05a041c67f0828b663098cbcc93989fbab4aa3bb010578f53b1db8574ba6596"
KC = {"cascade": "ed2c34d41cff8a2f8a85cf349c19112a931c398253210a61e49398f7995c79f9",
      "star": "f9c3075db7e2005c96081b71eddacf2c4b80811bc0083bd120a9d92b99abb1d8"}


def tlv(tag, data):
    return bytes([tag, len(data)]) + data


def goose(stream, sq, pcp=4):
    body = b"".join(tlv(tag, value) for tag,value in (
        (0x80,b"LAB/LLN0$GO$cb"), (0x82,b"LAB/LLN0$ds"), (0x83,stream.encode()),
        (0x84,b"\x00"*8), (0x85,b"\x01"), (0x86,bytes([sq])), (0x88,b"\x06"),
        (0x8a,b"\x01"), (0xab,tlv(0x83,b"\x00"))))
    app = tlv(0x61,body)
    eth = bytes.fromhex("010ccd010001024200000001")
    return eth + struct.pack(">HHHHHHH", 0x8100, pcp << 13, 0x88b8, 1000+STREAMS.index(stream), 8+len(app),0,0) + app


def trace(root, role, packets, drops=0):
    with (root / (role + ".pcap")).open("wb") as file:
        file.write(struct.pack("<IHHIIII",0xa1b23c4d,2,4,0,0,65535,1))
        for at, frame in sorted(packets, key=lambda p:p[0]):
            seconds, fraction = divmod(at,NS)
            file.write(struct.pack("<IIII",seconds,fraction,len(frame),len(frame)) + frame)
    (root/(role+".stderr")).write_text(f"{len(packets)} packets captured\n{drops} packets dropped by kernel\n")


def observations(root, *, drops=0, variant=False, suitable=True):
    end = END + TAIL
    times = (START-100000, START, START+NS//2, START+NS, END-100000, END)
    for i, role in enumerate(ROLES):
        frames = []
        for sid in STREAMS:
            for seq, at in enumerate(times):
                delay = i * (seq+1)*100000
                if variant and role=="uso2" and sid==STREAMS[0] and seq==2:
                    continue
                tag = 0 if variant and role=="uso1" and sid==STREAMS[1] and seq==2 else 4
                frames.append((at+delay,goose(sid,seq,tag)))
                if variant and role=="uso3" and sid==STREAMS[1] and seq==1:
                    frames.append((at+delay+1,goose(sid,seq)))
        trace(root,role,frames,drops if role=="uso2" else 0)
    proof = evidence(root/"kc.stderr",root)
    bounds = {r:dict(start_mono_ns=str(START-NS),end_mono_ns=str(end+NS),capture_drops=None) for r in ROLES}
    clock = dict(vm_boot_id="00000000-0000-4000-8000-000000000001",source="Linux software timestamp on one VM",
                 precision_ns=1, offset_brackets=[dict(mono_ns=str(t),realtime_ns=str(t),span_ns=42) for t in (START-NS,end+NS)],
                 suitable_for_latency=suitable,evidence=proof)
    return analyze_transport(root,START,END,TAIL,clock=clock,capture_bounds=bounds)


def fixture(root, topo="star", level=0):
    transport = observations(root)
    proof = evidence(root/"kc.stderr",root)
    counts = dict(bytes=200,packets=2,drops=0,overlimits=0)
    rate = live_contract.matrix_rate_kbps(level)
    size = live_contract.MATRIX_FRAME_BYTES
    meta = dict(run_id="00000000-0000-4000-8000-000000000002",git_head="c"*40,
                elf_sha256=BINARY,kc01_sha256=KC[topo],device_elf_sha256=DEVICE,schema_version="1.0.0",
                topology=topo,scenario="stationary_background",qos_profile=dict(name="measurement",qos_enabled=True,port_limit_mbps=100),
                qdisc_config_hash="b"*64, window=dict(settle_s=2,measure_s=2,rx_tail_s=TAIL/NS,cooldown_s=1,
                    started_at_utc="2026-01-02T03:04:05Z",measure_start_mono_ns=str(START),measure_end_mono_ns=str(END)),
                rate_l2_mbps=rate/1000,rate_l1_mbps=live_contract.rate_l1_kbps(rate,size)/1000,port_percent=level,
                port_percent_basis="nominal_L2",frame_bytes=size,repeat=1,plan_hash="1"*64,
                inventory=proof,isolation_before=proof,isolation_after=proof)
    roles = ["kc","uso1","uso2","uso3","bg"] + (["transit_far","transit_near"] if topo=="cascade" else [])
    ports = {r:dict(bridge="br-test",ifname="tap-"+r,ifindex=i+1,mode="four_bands",
                    bands={k:dict(counts) for k in ("Q0","Q1","Q2","Q3")},root=dict(counts)) for i,r in enumerate(roles)}
    queues = dict(before=proof,after=proof,ports=ports)
    frames = rate*1000*2//(size*8)
    total = dict(frames=frames,l2_bytes=frames*size,l1_bytes=frames*(size+live_contract.L1_OVERHEAD_BYTES),
                 l2_mbps=frames*size*8/(2e6),l1_mbps=frames*(size+live_contract.L1_OVERHEAD_BYTES)*8/(2e6))
    pacing = dict(seconds=[dict(index=i,offered_l2_mbps=total["l2_mbps"],delivered_l2_mbps=total["l2_mbps"]) for i in range(2)],
                  mean_offered_l2_mbps=total["l2_mbps"],max_abs_deviation_pct=0 if level else None,
                  seq64={side:dict(gaps=0,duplicates=0) for side in ("offered","delivered")},pcp0_fraction=1 if level else None)
    bg = dict(offered=total,delivered=total,generator_invoked=bool(level),pacing=pacing,evidence=[proof])
    fdb = dict(before=proof,after=proof,expected_egress_verified=True if level else None,zero_flood=True if level else None,
               witnesses=[dict(port_role=role,matching_bg_frames=0,capture_drops=0,complete=True) for role in ("uso2","uso3")])
    obs = dict(timeline=[dict(mono_ns=str(START+i*NS+42),age_ms=1,sqNum=i,stNum=1,status="active",tal_ms=500) for i in range(2)],
               min_age_ms=1,max_age_ms=1,sq_delta=1,all_active=True,confrev_mismatches=0)
    tel = dict(period_ms=1000,evidence=proof,pairs={k:copy.deepcopy(obs) for k in transport["pairs"]})
    final = dict(status="pass",project="0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d",summary=proof)
    return render_run(metadata=meta,background=bg,queues=queues,fdb=fdb,goose_transport=transport,
                      telemetry=tel,final_ac5_readback=final)


class RunArtifact(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_six_independent_wire_cohorts_and_tail(self):
        pairs = observations(self.folder,variant=True)["pairs"]
        self.assertEqual(len(pairs),6)
        self.assertTrue(all(p["tx"]==4 for p in pairs.values()))
        cmd = pairs["uso-02/kc01.commands"]
        self.assertEqual((cmd["matched"],cmd["lost"],cmd["jitter_ms"]["n"]), (3,1,1))
        process = pairs["uso-02/kc01.process"]
        self.assertEqual(process["latency_ms"],dict(n=4,min=.4,p50=.6,p95=1.0,p99=1.0,max=1.0))
        self.assertEqual(process["jitter_ms"],dict(n=3,min=.2,p50=.2,p95=.2,p99=.2,max=.2))
        self.assertEqual(pairs["uso-01/kc01.process"]["unexpected_tag"],{"tx":0,"rx":1})
        self.assertEqual(pairs["uso-01/kc01.process"]["matched"],4)
        self.assertEqual(pairs["uso-03/kc01.process"]["duplicates"],1)
        self.assertTrue(all(p["rx_only"]==0 for p in pairs.values()))

    def test_dropped_capture_and_unsuitable_clock(self):
        doc = observations(self.folder,drops=2,variant=True,suitable=False)
        row = doc["pairs"]["uso-02/kc01.commands"]
        self.assertEqual((row["coverage"],row["lost"],row["censored"]),("incomplete",0,1))
        self.assertEqual(row["kernel_capture_drops"],dict(tx=0,rx=2))
        self.assertIsNone(doc["worst_p99_pair"])
        for p in doc["pairs"].values():
            self.assertEqual(p["latency_ms"]["n"],0)
            self.assertIsNone(p["latency_ms"]["p99"])

    def test_valid_star_and_cascade_and_verified_evidence(self):
        for topo,level in (("star",0),("cascade",30)):
            with self.subTest(topo=topo):
                doc = fixture(self.folder,topo,level)
                validate_run(doc,self.folder)
                self.assertEqual(doc["background"]["generator_invoked"],bool(level))
                self.assertEqual(doc["outcomes"]["overall"],"warn")  # four frames per pair
                if level==0:
                    self.assertEqual(doc["background"]["offered"]["frames"],0)
                self.assertEqual(len(doc["goose_transport"]["pairs"]),6)
        with (self.folder/"kc.stderr").open("a") as out:
            out.write("changed")
        with self.assertRaisesRegex(ValueError,"changed evidence"):
            validate_run(doc,self.folder)

    def test_missing_block_identity_hash_window_and_collapsed_pairs(self):
        doc = fixture(self.folder)
        for block in doc:
            with self.subTest(block=block):
                candidate = copy.deepcopy(doc)
                del candidate[block]
                with self.assertRaises(ValueError):
                    validate_run(candidate)
        for key in ("qos_profile","qdisc_config_hash","window","device_elf_sha256"):
            with self.subTest(key=key):
                candidate = copy.deepcopy(doc)
                del candidate["metadata"][key]
                with self.assertRaises(ValueError):
                    validate_run(candidate)
        for key in ("goose_transport","telemetry"):
            candidate = copy.deepcopy(doc)
            candidate[key]["pairs"] = {name.split("/")[0]:p for name,p in candidate[key]["pairs"].items()}
            with self.assertRaises(ValueError):
                validate_run(candidate)

    def test_no_hidden_traffic_at_zero_and_no_fictitious_pass(self):
        doc = fixture(self.folder)
        for edit in ("generator", "total", "tag", "transit"):
            with self.subTest(edit=edit):
                candidate = copy.deepcopy(doc)
                if edit=="generator": candidate["background"]["generator_invoked"]=True
                if edit=="total": candidate["background"]["offered"]["frames"]=1
                if edit=="tag": next(iter(candidate["goose_transport"]["pairs"].values()))["unexpected_tag"]["rx"]=1
                if edit=="transit": candidate["queues"]["ports"]["transit_far"]=candidate["queues"]["ports"]["kc"]
                with self.assertRaises(ValueError):
                    validate_run(candidate)
