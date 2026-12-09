import json
from copy import deepcopy
from contextlib import ExitStack, nullcontext
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import stand_console as stand
from scenario_lifecycle import TERMINAL
from scenario_traffic import TARGETS


class ConsoleTests(unittest.TestCase):
    def test_browser_numeric_representation_survives_reorder_without_masking_edits(self):
        from lab_panel import preserve_runtime_values
        before = {"dataset": [
            {"name": "a", "type": "FLOAT32", "initial": 1.0},
            {"name": "b", "type": "FLOAT32", "initial": 2.0},
            {"name": "c", "type": "FLOAT32", "initial": 3.0},
        ]}
        edited = {"dataset": [
            {"type": "INT32", "name": "c", "initial": 3},
            {"initial": 1, "type": "FLOAT32", "name": "a"},
            {"name": "d", "type": "BOOLEAN", "initial": True},
            {"name": "b", "type": "FLOAT32", "initial": 2.5},
        ]}
        rows = preserve_runtime_values(before, edited)["dataset"]
        self.assertEqual([r["name"] for r in rows], ["c", "a", "d", "b"])
        self.assertIs(type(rows[0]["initial"]), int)
        self.assertEqual(list(rows[1]), list(before["dataset"][0]))
        self.assertIs(type(rows[1]["initial"]), float)
        self.assertIs(rows[2]["initial"], True)
        self.assertEqual(rows[3]["initial"], 2.5)

    def test_whole_float_initials_in_generated_rows_and_new_streams(self):
        from lab_panel import preserve_runtime_values
        stream = {"publisher": "kc", "stream_id": "kc.measure", "dataset": [
            {"name": "edited", "type": "FLOAT32", "initial": 2.5},
            {"name": "retyped", "type": "INT32", "initial": 5},
            {"name": "legacy", "type": "FLOAT32", "initial": 1},
        ]}
        before = {"publications": [stream], "subscriptions": []}
        edited = deepcopy(before)
        rows = edited["publications"][0]["dataset"]
        rows[0]["initial"] = 2
        rows[1]["type"] = "FLOAT32"
        rows += [{"name": "val", "type": "FLOAT32", "initial": 0},
                 {"name": "q", "type": "QUALITY", "initial": 0}]
        edited["subscriptions"].append(deepcopy(edited["publications"][0]))
        saved = json.loads(json.dumps(preserve_runtime_values(before, edited)))
        for key in ("publications", "subscriptions"):
            initial = {f["name"]: f["initial"] for f in saved[key][0]["dataset"]}
            self.assertEqual(initial, dict(edited=2, retyped=5, legacy=1, val=0, q=0))
            for name in ("edited", "retyped", "val"):
                self.assertIs(type(initial[name]), float)
            self.assertIs(type(initial["q"]), int)
            self.assertIs(type(initial["legacy"]), int if key == "publications" else float)

    def test_project_profile_uses_pinned_model_and_reserves_external_addresses(self):
        from config_core import device_document
        from lab_panel import project_stream_profile
        root = Path(__file__).resolve().parents[1]
        model = json.loads((root / "configs/project-nps-control.json").read_bytes())
        device = device_document(model, model["devices"][0])
        external = deepcopy(device["publications"][0])
        external.update(stream_id="remote.status", publisher="external")
        external["goose"].update(appid=31000, destination_mac="01:0C:CD:01:00:AA", gocb_ref="external/LLN0$GO$cb")
        device["subscriptions"] = [external]
        device["publications"][0]["goose"]["vlan"]["pcp"] = 0
        profile = project_stream_profile(root, [device])
        self.assertEqual(profile["template"], model["streams"][0])
        self.assertEqual(profile["source"]["sha256"], device["source_project_sha256"])
        self.assertEqual(profile["address_pool"]["appid_first"], model["streams"][0]["goose"]["appid"])
        self.assertIn(31000, profile["occupied"]["appids"])
        self.assertIn("01:0c:cd:01:00:aa", profile["occupied"]["macs"])
        self.assertIn("remote.status", profile["occupied"]["stream_ids"])
        with tempfile.TemporaryDirectory() as empty:
            fallback = project_stream_profile(Path(empty), [device])
            self.assertEqual(fallback["source"]["kind"], "project-publication")
            self.assertEqual(fallback["template"]["goose"]["vlan"]["pcp"], 0)
            self.assertIsNone(project_stream_profile(Path(empty), [{**device, "publications": []}]))

    @unittest.skipUnless(sys.platform == "linux", "Проектный реестр использует Linux flock")
    def test_gocb_dataset_subscription_roundtrip_through_project_registry(self):
        self.check_gocb_roundtrip(running=False)

    @unittest.skipUnless(sys.platform == "linux", "Проектный реестр использует Linux flock")
    def test_float32_add_edit_remove_preserves_runtime_and_registry_bytes(self):
        self.check_gocb_roundtrip(running=True)

    def check_gocb_roundtrip(self, running):
        from config_core import device_document, validate
        from lab_devices import DEVICE_CONF, write_json
        from lab_panel import Panel
        from shutil import copyfile
        from uuid import uuid4
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            panel = Panel.__new__(Panel)
            panel.args = SimpleNamespace(root=Path(__file__).resolve().parents[1], state=Path(temp),
                                         project=str(uuid4()), runtime_binary=None)
            panel.lock = Lock()
            model = json.loads((panel.args.root / "configs/project-nps-control.json").read_bytes())
            keys = [str(uuid4()), str(uuid4())]
            configs = [device_document(model, row) for row in model["devices"][:2]]
            paths = [panel.args.state / panel.args.project / "devices" / (key + ".json") for key in keys]
            nodes = []
            for key, path, config in zip(keys, paths, configs):
                write_json(path, config)
                nodes.append({"node_id": key, "name": config["device"]["device_id"],
                              "node_type": "docker", "status": "stopped", "properties": {"container_id": None}})
            panel.request = Mock(return_value=nodes)
            hashes = [sha256(path.read_bytes()).digest() for path in paths]
            runtime = Path(temp, "container", DEVICE_CONF.lstrip("/"))
            pending = runtime.with_suffix(".json.pending")
            if running:
                # Replace only the Docker/process boundary. The panel prepares real JSON
                # files, installs the same bytes presented for validation and persists the registry.
                cid = "a" * 64
                publisher_node = nodes[0]
                publisher_node.update(status="started", properties={"container_id": cid})
                runtime.parent.mkdir(parents=True)
                copyfile(paths[0], runtime)

                def docker(args, **kwargs):
                    if args[1] == "ps":
                        return f"{cid} GNS3.{publisher_node['name']}.{panel.args.project}"
                    if args[1] == "cp" and args[-1] == f"{cid}:{DEVICE_CONF}.pending":
                        copyfile(args[2], pending)
                    elif args[-2:] == ["--check-config", DEVICE_CONF + ".pending"]:
                        self.assertEqual(validate(json.loads(pending.read_bytes())), [])
                    elif args[:4] == ["docker", "exec", "-i", cid] and args[-1] == "/proc":
                        return "test-run"
                    elif args[:4] == ["docker", "exec", cid, "head"]:
                        return "event=DEVICE_STARTED "
                    else:
                        self.fail(f"Unexpected container call: {args}")
                    return ""

                def install_file(container, destination, source, binary):
                    self.assertEqual((container, destination), (cid, DEVICE_CONF))
                    self.assertEqual(source.read_bytes(), pending.read_bytes())
                    copyfile(source, runtime)

                stack.enter_context(patch("lab_panel.remote_run", side_effect=docker))
                stack.enter_context(patch("lab_panel.interface_flags", return_value={"UP", "LOWER_UP"}))
                stack.enter_context(patch("lab_panel.stop_managed_runtime"))
                stack.enter_context(patch("lab_panel.launch_runtime", side_effect=install_file))

            def preview(index, draft):
                current = json.loads(paths[index].read_bytes())
                info = {"initial": current, "kind": "device"}
                revision = panel.draft("node", keys[index], info)["revision"]
                # The browser sends integral FLOAT32 values such as 1200.0 as 1200 in JSON.
                def js_number(text):
                    number = float(text)
                    return int(number) if number.is_integer() else number
                submitted = json.loads(json.dumps(draft), parse_float=js_number)
                saved = panel.draft("node", keys[index], info, {"revision": revision, "config": submitted})
                self.assertEqual(saved["errors"], [])
                revision = saved["revision"]
                receipt = panel.apply_device_draft(keys[index], nodes[index]["name"], revision, preview=True)
                return revision, receipt

            def apply(index, revision, receipt):
                panel.apply_device_draft(keys[index], nodes[index]["name"], revision, expected=receipt["token"])
                if running and index == 0:
                    self.assertEqual(runtime.read_bytes(), paths[0].read_bytes())
                    # Preserve number lexemes: both 5 and 5e0 must fail an expected "5.0".
                    config = json.loads(runtime.read_bytes(), parse_float=str, parse_int=str)
                    original = next(s for s in configs[0]["publications"] if s["stream_id"] == "kc01.process")
                    current = next(s for s in config["publications"] if s["stream_id"] == "kc01.process")
                    integral = {f["name"]: f["initial"] for f in original["dataset"]
                                if f["type"] == "FLOAT32" and f["initial"].is_integer()}
                    self.assertTrue({5.0, 1200.0, 1480.0} <= set(integral.values()))
                    self.assertEqual({f["name"]: f["initial"] for f in current["dataset"] if f["name"] in integral},
                                     {name: str(value) for name, value in integral.items()})

            publication = deepcopy(configs[0]["publications"][0])
            publication["stream_id"] = "engineering.gocb"
            publication["goose"].update(appid=40101, destination_mac="01:0c:cd:01:00:cc",
                                        gocb_ref="engineering/LLN0$GO$control", conf_rev=1)
            publication["dataset"] = [
                {"name": "ready", "type": "BOOLEAN", "initial": False},
                {"name": "flow.val", "type": "FLOAT32", "initial": 0.0},
                {"name": "flow.q", "type": "QUALITY", "initial": 0},
                {"name": "flow.t", "type": "UTC_TIME", "initial": "0000000000000000"},
            ]
            publisher = deepcopy(configs[0])
            publisher["publications"].append(publication)
            revision, receipt = preview(0, publisher)
            with self.assertRaisesRegex(ValueError, "после просмотра"):
                panel.apply_device_draft(keys[0], nodes[0]["name"], revision, expected="stale")
            self.assertEqual(sha256(paths[0].read_bytes()).digest(), hashes[0])
            apply(0, revision, receipt)
            self.assertEqual(json.loads(paths[0].read_bytes())["publications"][-1], publication)
            subscriber = deepcopy(configs[1])
            subscriber["subscriptions"].append(publication)
            apply(1, *preview(1, subscriber))
            publication["dataset"].append({"name": "pressure", "type": "INT32", "initial": 20})
            rev, update = preview(0, publisher)
            self.assertEqual({d["name"] for d in update["devices"]}, {n["name"] for n in nodes})
            apply(0, rev, update)
            observed = json.loads(paths[1].read_bytes())["subscriptions"][-1]
            self.assertEqual(observed["dataset"], publication["dataset"])
            self.assertEqual(observed["goose"]["conf_rev"], 2)
            apply(0, *preview(0, configs[0]))
            self.assertEqual([sha256(path.read_bytes()).digest() for path in paths], hashes)
            if running:
                self.assertEqual(sha256(runtime.read_bytes()).digest(), hashes[0])

    def test_inventory_uses_mappings_and_kernel_peers_on_both_shapes(self):
        project = next(iter(TARGETS))
        for pair in (False, True):
            with self.subTest(pair=pair):
                front = {"node_id": "aa", "name": "North", "status": "started", "node_type": "cloud"}
                far = dict(front, node_id="bb", name="South", x=0, y=-140)
                dev = dict(front, node_id="dd", name="P21", node_type="docker", properties={"mac_address":"00:00:00:00:01:aa"})
                source = dict(dev, node_id=stand.bg.node_id(project), name="fixture-from-gns3", status="stopped")
                nodes = [front, dev, source] + ([far] if pair else [])
                bridge_ids = {"br-primary":"aa", **({"br-wan":"bb"} if pair else {})}
                panel = Mock()
                panel.args = SimpleNamespace(project=project, state=Path("."))
                panel.scenario_bridges.return_value = bridge_ids
                panel.switch_nodes.return_value = set(bridge_ids.values())
                panel.switch_bridge.side_effect = lambda id: next(b for b, i in bridge_ids.items() if i == id)
                end = lambda i, p: {"node_id": i, "port_number": p}
                panel.switch_mappings.return_value = {("aa",0):"work-A",("aa",1):"work-B"}
                panel.request.side_effect = lambda group: nodes if group == "nodes" else [
                    {"nodes":[end("aa",0),end("dd",0)]}, {"nodes":[end("aa",1),end(source["node_id"],0)]}]
                panel.device_config.return_value = {"publications": [], "subscriptions": []}
                ovs = {p:{"bridge":"br-primary","labelled":False} for p in ("work-A","work-B")}
                interfaces = []
                if pair:
                    ovs.update({"near-A":{"bridge":"br-primary","labelled":True}, "far-B":{"bridge":"br-wan","labelled":True}})
                    interfaces = [{"ifindex":11,"ifname":"near-A","link_index":13,"linkinfo":{"info_kind":"veth"}},
                                  {"ifindex":13,"ifname":"far-B","link_index":11,"linkinfo":{"info_kind":"veth"}}]
                with patch.object(stand, "read_devices", return_value={}), patch.object(stand, "lock_status", return_value={"blocked":False}), \
                        patch.object(stand,"ovs_outputs",return_value=ovs), \
                        patch.object(stand.subprocess,"check_output",side_effect=[b"[]",json.dumps(interfaces).encode()]):
                    view = stand.inventory(panel, TERMINAL)
                self.assertEqual(len(view["nodes"]), len(nodes))
                self.assertEqual(view["ports"]["work-A"]["peer_node_id"], "dd")
                self.assertEqual(view["ports"]["work-A"]["port_number"], 0)
                self.assertNotIn("x", view["nodes"][0])
                self.assertEqual({n["kind"] for n in view["nodes"]}, {"device","ovs","background"})
                self.assertEqual(len(panel.console_inventory[1]), 4 if pair else 2)
                if pair:
                    layout = next(n for n in view["nodes"] if n["node_id"] == "bb")
                    self.assertEqual((layout["x"], layout["y"]), (0, -140))
                    self.assertEqual(view["ports"]["near-A"]["peer_node_id"], "bb")
                    self.assertEqual(view["ports"]["far-B"]["peer_node_id"], "aa")

    def test_carrier_is_read_from_interface_and_missing_signal_stays_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "peer").mkdir()
            signal = root / "peer" / "carrier"
            for raw, expected in (("1\n", 1), ("0\n", 0), ("unknown", None)):
                signal.write_text(raw)
                ports = stand.interface_counters(["peer", "missing"], [], root)
                self.assertEqual(ports["peer"]["carrier"], expected)
                self.assertIsNone(ports["missing"]["carrier"])

    def test_multiple_independently_discovered_veth_pairs_exclude_unrelated_namespaces(self):
        labels = ["fiber-x","fiber-y","trunk-c","trunk-d","foreign1","foreign2","one-sided"]
        outputs = {name:{"bridge":"br" + str(i % 2)} for i,name in enumerate(labels)}
        make = lambda name,idx,peer: {"ifindex":idx,"ifname":name,"link":peer,"linkinfo":{"info_kind":"veth"}}
        rows = [make(labels[i],i+1,labels[i ^ 1]) for i in range(6)]
        rows[4]["link_netnsid"] = 0
        rows.append(make("one-sided",12,"trunk-c"))
        with tempfile.TemporaryDirectory() as temp:
            found = list(stand.kernel_pairs(rows,outputs,Path(temp)))
        self.assertEqual(found,[("fiber-x","fiber-y"),("trunk-c","trunk-d")])

    def test_busy_or_unavailable_signal_pauses_before_reading_any_counters(self):
        panel = Mock()
        for active, held, unknown in ((True,False,False),(False,True,False),(False,None,True),(False,False,False)):
            panel.scenario_runs.status.return_value = {"status":"running"} if active else None
            with patch.object(stand, "exclusive_owner", return_value=held, side_effect=OSError() if unknown else None):
                status = stand.lock_status(panel, TERMINAL)
                self.assertEqual(status["blocked"], bool(active or held or unknown))
                if status["blocked"]:
                    with patch.object(stand.subprocess, "check_output") as run:
                        self.assertTrue(stand.counters(panel, TERMINAL)["paused"])
                        run.assert_not_called()

    def test_http_console_writes_refused_in_manual_or_automated_run_before_dispatch(self):
        from lab_panel import handler
        with tempfile.TemporaryDirectory() as root:
            args = SimpleNamespace(root=Path(root), origin="http://panel")
            panel = Mock()
            panel.args.project = "fixture"
            cls = handler(args, [panel])
            request = cls.__new__(cls)
            request.headers = {"Origin":args.origin}
            request.reply, request.process = Mock(), Mock()
            for path in ("/node/x/topology", "/node/x", "/node/x/ovs", "/project-qos", "/common-qos"):
                request.path = "/panel/fixture" + path + "?stand=1"
                for mode in ("manual", "scenario"):
                    panel.scenario_runs.status.return_value = {"mode":mode,"status":"running"}
                    with patch.object(stand,"shared_lease",return_value=nullcontext()):
                        request.do_POST()
                    self.assertEqual(request.reply.call_args.args[0],409)
                    request.process.assert_not_called()
            request.path = "/panel/fixture/node/x/topology"
            with patch.object(stand, "shared_lease", return_value=nullcontext()):
                request.do_POST()
            self.assertEqual(request.reply.call_args.args[0], 409)
            request.process.assert_not_called()

    def test_unknown_queue_is_not_zero_and_root_drops_are_not_double_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "dummy" / "statistics"
            path.mkdir(parents=True)
            (path / "tx_bytes").write_text("9216")
            rows = [{"dev":"dummy","kind":"htb","root":True,"handle":"1:","drops":12},
                    {"dev":"dummy","kind":"ets","handle":"20:","drops":12},
                    {"dev":"dummy","kind":"bfifo","parent":"20:1","packets":210,"bytes":18900,"drops":0},
                    {"dev":"dummy","kind":"pfifo","parent":"20:4","bytes":24000,"drops":12}]
            got = stand.interface_counters(["dummy","gone"], rows, root)
            self.assertEqual(got["dummy"]["drops"], 12)
            self.assertEqual(got["dummy"]["tx_bytes"], 9216)
            self.assertIsNone(got["dummy"]["tx_packets"])
            self.assertIsNone(got["dummy"]["queues"]["Q3"]["packets"])
            self.assertEqual(got["dummy"]["queues"]["Q0"]["drops"], 0)
            self.assertNotIn("Q1", got["dummy"]["queues"])
            self.assertIsNone(got["gone"]["drops"])

    def test_background_rate_and_active_frame_come_from_kernel_and_process(self):
        project, (alias, target, *_) = next(iter(TARGETS.items()))
        node = {"status":"started","ports":[{"adapter_number":0,"port_number":0,"name":"eth-data"}]}
        qdisc = [{"kind":"tbf","root":True,"options":{"rate":7_654_321}}]
        top = f"PID                 COMMAND\n9112                /bin/sleep infinity\n17044               /usr/local/bin/goose-bg-source live {alias} 1200 344 0 15\n"
        with patch.object(stand.bg, "running_container", return_value="cid"), patch.object(
                stand.subprocess, "check_output", side_effect=[json.dumps(qdisc).encode(),top]) as run:
            detail = stand.background_detail(project,node,{target:{"name":"new-peer"}},False)
        self.assertIn("eth-data",run.call_args_list[0].args[0])
        self.assertEqual(run.call_args_list[1].args[0],["docker","top","cid","-eo","pid,args"])
        self.assertEqual((detail["state"],detail["frame_bytes"],detail["limit_bps"],detail["target_name"]),
                         ("running",344,61_234_568,"new-peer"))

    def test_idle_process_table_uses_executable_column_only(self):
        project = next(iter(TARGETS))
        node = {"status":"started","ports":[{"adapter_number":0,"port_number":0,"name":"eth-data"}]}
        top = "PID      COMMAND\n 9112    /bin/sleep infinity\n 9156    logger goose-bg-source\n"
        with patch.object(stand.bg,"running_container",return_value="cid"), patch.object(
                stand.subprocess,"check_output",side_effect=[b"[]",top]):
            data = stand.background_detail(project,node,{},False)
        self.assertEqual((data["state"], data["source"]), ("idle","profile"))

    @unittest.skipUnless(sys.platform == "linux", "Проверка реального Linux flock и /proc/locks")
    def test_exclusive_run_rejects_write_and_reader_does_not_acquire_lease(self):
        import fcntl
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "lease"
            with path.open("wb") as file, patch.object(stand, "LEASE",path):
                self.assertFalse(stand.exclusive_owner(path,Path("/proc/locks")))
                with stand.shared_lease():
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(file,fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(file,fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(stand.exclusive_owner(path,Path("/proc/locks")))
                with self.assertRaises(stand.ConsoleLocked):
                    with stand.shared_lease():
                        self.fail("A measurement allowed a settings write")


if __name__ == "__main__":
    unittest.main()
