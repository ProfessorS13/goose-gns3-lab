"""Replay timed DataSet value changes through the GOOSE Lab panel API."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from itertools import groupby
import json
import math
from pathlib import Path
import re
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID, uuid4


@dataclass(frozen=True)
class Action:
    at_ms: int
    node: str
    stream: str
    values: tuple | dict

    @property
    def target(self):
        return self.node, self.stream


PHASES = {"warmup": "settle_s", "rx_tail": "rx_tail_s", "cooldown": "cooldown_s"}
EVENT_WINDOW = {"settle_s": 2, "rx_tail_s": 1, "cooldown_s": 2}


def scenario_window(document):
    values = document.get("window", {})
    if not isinstance(values, dict) or set(values) - EVENT_WINDOW.keys():
        raise ValueError("Неизвестные параметры фаз сценария.")
    result = dict(EVENT_WINDOW)
    for key, value in values.items():
        if type(value) not in (int, float) or not 0 <= value <= 600 or abs(value * 1000 - round(value * 1000)) > 1e-8:
            raise ValueError(f"{key}: требуется длительность 0–600 с с точностью до миллисекунды.")
        result[key] = value
    return result


def script_document(name, source):
    actions = []
    window = {}
    for line, raw in enumerate(source.splitlines(), 1):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        phase = re.fullmatch(r"(warmup|rx_tail|cooldown)\s*\(\s*(\d{1,6})\s*\)", text)
        if phase:
            key = PHASES[phase[1]]
            if key in window or int(phase[2]) > 600000:
                raise ValueError(f"Строка {line}. Повторная директива или длительность вне диапазона.")
            window[key] = int(phase[2]) / 1000
            continue
        command = re.fullmatch(r"(?:at\s*)?\((.*)\)", text)
        if command is None:
            raise ValueError(f"Строка {line}. Ожидается at(время, узел, публикация, значения).")
        try:
            parts = command[1]
            head, _, values = parts.partition("[")
            if values.endswith("]") and re.search(r"\w\s*=", values):
                if not head.rstrip().endswith(","):
                    raise ValueError("Перед списком полей нужна запятая.")
                args = json.loads("[" + head.rstrip().removesuffix(",") + "]")
                assignments = {}
                for assignment in values[:-1].split(","):
                    field, equal, literal = assignment.partition("=")
                    field = field.strip()
                    if not equal or not re.fullmatch(r"[A-Za-z_][\w.-]*", field) or field in assignments:
                        raise ValueError(f"Некорректное или повторное имя поля: {field}.")
                    assignments[field] = json.loads(literal)
                args.append(assignments)
            else:
                args = json.loads("[" + parts + "]")
        except ValueError as error:
            raise ValueError(f"Строка {line}. {error}") from error
        if len(args) != 4:
            raise ValueError(f"Строка {line}. Нужны четыре аргумента at(...).")
        actions.append(dict(zip(("at_ms", "node", "stream", "values"), args)))
    return {"version": 1, "name": name, "actions": actions, **({"window": window} if window else {})}


def scenario_script(scenario):
    window = scenario_window(scenario)
    lines = [f"{directive}({round(window[key] * 1000)})"
             for directive, key in PHASES.items() if key in scenario.get("window", {})]
    for action in scenario["actions"]:
        args = [json.dumps(action[field], ensure_ascii=False) for field in ("at_ms", "node", "stream")]
        values = action["values"]
        if isinstance(values, dict):
            args.append("[" + ", ".join(f"{name}={json.dumps(value)}" for name, value in values.items()) + "]")
        else:
            args.append(json.dumps(values))
        lines.append("at(" + ", ".join(args) + ")")
    return "\n".join(lines) + ("\n" if lines else "")


def read_scenario(path, *, allow_names=False):
    source = path.read_bytes()
    document = source
    if path.suffix.lower() == ".goose":
        document = json.dumps(script_document(path.stem, source.decode("utf-8-sig")), allow_nan=False)
    name, actions = load_scenario(document, allow_names=allow_names)
    return source, name, actions


def load_scenario(source, *, allow_names=False):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}.")
            result[key] = value
        return result

    document = json.loads(source, object_pairs_hook=unique_keys)
    if (not isinstance(document, dict) or set(document) - {"window"} != {"version", "name", "actions"}
            or type(document["version"]) is not int or document["version"] != 1
            or not isinstance(document["name"], str) or not document["name"].strip()
            or not isinstance(document["actions"], list) or not document["actions"]):
        raise ValueError("Expected a v1 scenario with a name and at least one action.")
    scenario_window(document)
    actions = []
    targets_at_time = set()
    for index, row in enumerate(document["actions"], 1):
        if not isinstance(row, dict) or set(row) != {"at_ms", "node", "stream", "values"}:
            raise ValueError(f"Action {index}: expected at_ms, node, stream and values.")
        at, node, stream, values = (row[key] for key in ("at_ms", "node", "stream", "values"))
        if type(at) is not int or at < 0 or (actions and at < actions[-1].at_ms):
            raise ValueError(f"Action {index}: at_ms must be a nonnegative integer in chronological order.")
        try:
            node = str(UUID(node)) if isinstance(node, str) else None
        except ValueError:
            node = row["node"] if allow_names and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", node) else None
        if node is None:
            allowed = "a GOOSE node name or UUID" if allow_names else "a GNS3 node UUID"
            raise ValueError(f"Action {index}: node must be {allowed}.")
        if not isinstance(stream, str) or not stream.strip() or not isinstance(values, (list, dict)):
            raise ValueError(f"Action {index}: expected a stream ID and DataSet values.")
        if isinstance(values, dict) and (not values or any(not re.fullmatch(r"[A-Za-z_][\w.-]*", field)
                                                          for field in values)):
            raise ValueError(f"Action {index}: expected named DataSet fields.")
        if any(type(value) not in (bool, int, float, str)
               or (type(value) is str and not re.fullmatch(r"[0-9A-Fa-f]{16}", value))
               or (type(value) is float and not math.isfinite(value))
               for value in (values.values() if isinstance(values, dict) else values)):
            raise ValueError(f"Action {index}: expected boolean, finite number or 16 hex digits for UTC_TIME.")
        action = Action(at, node, stream, values if isinstance(values, dict) else tuple(values))
        if actions and at != actions[-1].at_ms:
            targets_at_time.clear()
        if action.target in targets_at_time:
            raise ValueError(f"Action {index}: combine simultaneous values for {stream} into one action.")
        targets_at_time.add(action.target)
        actions.append(action)
    return document["name"], actions


class PanelRequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class PanelClient:
    def __init__(self, api, origin, project):
        self.root = f"{api.rstrip('/')}/panel/{project}"
        self.origin = origin

    def dataset(self, action, state=None):
        url = f"{self.root}/node/{action.node}/dataset"
        headers = {"Origin": self.origin}
        data = None
        if state is None:
            url += "?" + urlencode({"stream": action.stream})
        else:
            values = materialize_values(action, state["fields"], state["values"])
            data = json.dumps({"stream": action.stream, "run": state["run"],
                               "revision": state["revision"], "values": values},
                              allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            with urlopen(Request(url, data=data, headers=headers), timeout=10) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                try:
                    message = json.load(error).get("error", error.reason)
                except ValueError:
                    message = error.reason
            raise PanelRequestError(error.code, message) from error


def validate_values(action, fields, index):
    if isinstance(action.values, dict):
        known = {field["name"]: field for field in fields}
        unknown = action.values.keys() - known.keys()
        if unknown:
            raise ValueError(f"Шаг {index}. Неизвестные поля: {', '.join(sorted(unknown))}.")
        items = ((value, known[name]) for name, value in action.values.items())
    else:
        if len(action.values) != len(fields):
            raise ValueError(f"Action {index}: expected {len(fields)} fields for {action.stream}.")
        items = zip(action.values, fields)
    for value, field in items:
        kind = field["type"]
        valid = ((kind == "BOOLEAN" and type(value) is bool)
                 or (kind == "QUALITY" and type(value) is int and 0 <= value <= 8191)
                 or (kind == "UTC_TIME" and type(value) is str and re.fullmatch(r"[0-9A-Fa-f]{16}", value))
                 or (kind == "INT32" and type(value) is int and -2**31 <= value < 2**31)
                 or (kind == "FLOAT32" and type(value) in (int, float)
                     and -3.4028234663852886e38 <= value <= 3.4028234663852886e38
                     and math.isfinite(value)))
        if not valid:
            raise ValueError(f"Action {index}: {field['name']} expects {kind}.")


def materialize_values(action, fields, current):
    if isinstance(action.values, dict):
        if len(fields) != len(current):
            raise ValueError(f"Структура DataSet {action.stream} изменилась.")
        return [action.values.get(field["name"], old) for field, old in zip(fields, current)]
    return action.values


def preflight(client, actions):
    states = {}
    for index, action in enumerate(actions, 1):
        if action.target not in states:
            states[action.target] = client.dataset(action)
        validate_values(action, states[action.target]["fields"], index)
    return states


def action_details(index, action, state):
    return {"index": index, "node": action.node, "stream": action.stream,
            "scheduled_ms": action.at_ms, "values": action.values,
            "device_run": state["run"], "expected_revision": state["revision"]}


def dispatch_node(client, rows, states, record, start):
    times = []
    error = None
    for index, action in rows:
        state = states[action.target]
        details = action_details(index, action, state)
        if error is not None:
            record("action_skipped", **details, reason="previous_command_failed_on_node")
            continue
        record("action_dispatched", **details)
        dispatch_us = (time.monotonic_ns() - start) // 1000
        times.append(dispatch_us)
        details.update(dispatch_us=dispatch_us, dispatch_ms=dispatch_us // 1000)
        try:
            updated = client.dataset(action, state)
            updated.setdefault("fields", state["fields"])
            revision = updated["revision"]
        except (OSError, ValueError, KeyError) as failure:
            error = failure
            rejected = isinstance(failure, PanelRequestError) and 400 <= failure.status < 500
            record("action_failed", **details, outcome="rejected" if rejected else "unknown", error=str(failure))
            continue
        completed_us = (time.monotonic_ns() - start) // 1000
        states[action.target] = updated
        record("action_applied", **details, revision=revision, completed_us=completed_us,
               completed_ms=completed_us // 1000)
    return times, error


def replay(client, actions, states, record):
    worker_count = len({action.node for action in actions})
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        start = time.monotonic_ns()
        for at_ms, rows in groupby(enumerate(actions, 1), key=lambda row: row[1].at_ms):
            per_node = {}
            for last_index, action in rows:
                per_node.setdefault(action.node, []).append((last_index, action))
            deadline = start + at_ms * 1_000_000
            while (remaining := deadline - time.monotonic_ns()) > 0:
                time.sleep(min(remaining / 1e9, 1))
            futures = [pool.submit(dispatch_node, client, group, states, record, start)
                       for group in per_node.values()]
            results = [future.result() for future in futures]
            dispatches = [at for times, _ in results for at in times]
            planned = sum(map(len, per_node.values()))
            if planned > 1:
                record("group_dispatched", scheduled_ms=at_ms, planned=planned, dispatched=len(dispatches),
                       first_dispatch_us=min(dispatches), last_dispatch_us=max(dispatches),
                       dispatch_span_us=max(dispatches) - min(dispatches))
            for _, error in results:
                if error is not None:
                    for index, action in enumerate(actions[last_index:], last_index + 1):
                        record("action_skipped",
                               **action_details(index, action, states[action.target]),
                               reason="previous_group_failed")
                    raise error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", type=Path)
    parser.add_argument("--project", type=UUID)
    parser.add_argument("--api", default="http://127.0.0.1:3082")
    parser.add_argument("--origin", default="http://127.0.0.1:3081")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--validate-file", action="store_true", help="validate the scenario JSON without contacting GNS3")
    mode.add_argument("--check", action="store_true", help="validate against running devices without changing values")
    mode.add_argument("--journal", type=Path, help="execute and write a new JSON Lines journal")
    args = parser.parse_args()
    if not args.validate_file and args.project is None:
        parser.error("--project is required with --check or --journal")
    try:
        source, name, actions = read_scenario(args.scenario, allow_names=args.validate_file)
        if args.validate_file:
            print(f"SCENARIO_FILE_OK: {len(actions)} actions, {len({action.target for action in actions})} publication targets")
            return
        from measurement_qos import require_matrix
        require_matrix(args.project, args.api, args.origin)
        client = PanelClient(args.api, args.origin, args.project)
        states = preflight(client, actions)
        if args.check:
            print(f"SCENARIO_OK: {len(actions)} actions, {len(states)} publication targets")
            return
        execution = str(uuid4())
        log_lock = Lock()
        with args.journal.open("x", encoding="utf-8") as journal:
            def record(event, **details):
                row = {"execution": execution, "event": event,
                       "utc": datetime.now(timezone.utc).isoformat(), **details}
                with log_lock:
                    journal.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                    journal.flush()

            record("scenario_started", name=name, project=str(args.project),
                   scenario_sha256=sha256(source).hexdigest(), actions=len(actions),
                   timing_source="client_monotonic")
            try:
                replay(client, actions, states, record)
            except KeyboardInterrupt:
                record("scenario_finished", status="cancelled")
                raise
            except (OSError, ValueError, KeyError):
                record("scenario_finished", status="failed")
                raise
            record("scenario_finished", status="completed")
    except KeyboardInterrupt:
        parser.exit(130, "Scenario cancelled. Check the journal for the last dispatched action.\n")
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Scenario failed: {error}\n")


if __name__ == "__main__":
    main()
