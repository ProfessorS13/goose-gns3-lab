"""Generate a GOOSE DataSet draft or derive a complete project profile."""

import argparse
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
from random import Random

from jsonschema import Draft202012Validator

from config_core import ROOT, encoded, load_json, validate


TYPES = ("BOOLEAN", "INT32", "FLOAT32")
VALUE_BYTES = {"BOOLEAN": 1, "INT32": 5, "FLOAT32": 5}
PUBLISHER_BUFFER_BYTES = 1518
MAX_PUBLICATIONS = 64


@lru_cache(maxsize=1)
def publication_validator():
    schema = load_json(ROOT / "schemas/device.schema.json")["properties"]["publications"]["items"]
    return Draft202012Validator(schema)


def tlv_size(content_bytes):
    length_bytes = 1
    if content_bytes >= 128:
        length_bytes += (content_bytes.bit_length() + 7) // 8
    return 1 + length_bytes + content_bytes


def max_frame_bytes(stream):
    """Conservative BER bound for the supported fields, excluding Ethernet FCS."""
    goose = stream["goose"]
    references = sum(tlv_size(len(goose[key].encode("ascii"))) for key in
                     ("gocb_ref", "dataset_ref", "go_id"))
    # TAL, stNum, sqNum, confRev and entry count can require a leading zero.
    fixed_fields = 5 * tlv_size(5) + tlv_size(8) + 2 * tlv_size(1)
    values = sum(tlv_size(VALUE_BYTES[field["type"]]) for field in stream["dataset"])
    ethernet_header = 18 if goose["vlan"]["enabled"] else 14
    return ethernet_header + 8 + tlv_size(references + fixed_fields + tlv_size(values))


def generate(stream, counts, *, seed=None, mtu=1500):
    error = next(publication_validator().iter_errors(stream), None)
    if error is not None:
        raise ValueError("Исправьте конфигурацию публикации: " + error.message)
    if not isinstance(counts, dict) or not counts.keys() <= set(TYPES) or any(
            type(value) is not int or not 0 <= value <= 64 for value in counts.values()):
        raise ValueError("Укажите целое количество полей каждого типа от 0 до 64.")
    if not 1 <= sum(counts.values()) <= 64:
        raise ValueError("DataSet должен содержать от 1 до 64 полей.")
    if seed is not None and (type(seed) is not int or not 0 <= seed <= 2**32 - 1):
        raise ValueError("Seed должен быть целым числом от 0 до 4294967295.")
    if type(mtu) is not int or not 68 <= mtu <= 65535:
        raise ValueError("MTU должен быть целым числом от 68 до 65535.")

    rng = Random(seed) if seed is not None else None
    draft = deepcopy(stream)
    fields = []
    for kind in TYPES:
        for _ in range(counts.get(kind, 0)):
            value = rng.random() if rng is not None else 0
            initial = {"BOOLEAN": value >= 0.5, "INT32": int(value * 2**31), "FLOAT32": value}[kind]
            fields.append({"name": f"signal_{len(fields) + 1:03d}", "type": kind, "initial": initial})
    old_layout = [(field["name"], field["type"]) for field in stream["dataset"]]
    if old_layout != [(field["name"], field["type"]) for field in fields]:
        if draft["goose"]["conf_rev"] >= 2**32 - 1:
            raise ValueError("Достигнуто максимальное значение confRev.")
        draft["goose"]["conf_rev"] += 1
    draft["dataset"] = fields

    size = max_frame_bytes(draft)
    ethernet_header = 18 if draft["goose"]["vlan"]["enabled"] else 14
    limit = min(mtu + ethernet_header, PUBLISHER_BUFFER_BYTES)
    if size > limit:
        raise ValueError(f"Верхняя оценка размера кадра {size} Б превышает допустимые {limit} Б.")
    return {"stream": draft, "frame_bytes_upper_bound": size, "frame_limit_bytes": limit}


def generate_batch(device, template, existing, draft, groups, *, mtu=1500):
    if not isinstance(draft, list) or len(draft) > MAX_PUBLICATIONS or any(
            not publication_validator().is_valid(stream) or stream["publisher"] != device for stream in draft):
        raise ValueError("Исправьте поля существующих публикаций в черновике.")
    if not isinstance(groups, list) or not 1 <= len(groups) <= MAX_PUBLICATIONS:
        raise ValueError("Добавьте хотя бы одну группу DataSet.")
    for group in groups:
        if (not isinstance(group, dict) or set(group) != {"copies", "counts", "period_ms"}
                or type(group["copies"]) is not int or not 1 <= group["copies"] <= MAX_PUBLICATIONS
                or type(group["period_ms"]) is not int or not 1 <= group["period_ms"] <= 2**31 - 1):
            raise ValueError("Укажите число копий от 1 до 64 и положительный период в мс.")
    if len(draft) + sum(group["copies"] for group in groups) > MAX_PUBLICATIONS:
        raise ValueError("В устройстве может быть не более 64 публикаций.")
    occupied = [*existing, *draft]
    identifiers = {stream["stream_id"] for stream in occupied}
    appids = {stream["goose"]["appid"] for stream in occupied}
    references = {stream["goose"][key] for stream in occupied for key in ("gocb_ref", "dataset_ref", "go_id")}
    result = []
    index, appid = 1, 1100
    for group in groups:
        for _ in range(group["copies"]):
            while True:
                stream_id = f"{device}.stream-{index}"
                gocb_ref = f"{device}/LLN0$GO$gcb{index}"
                dataset_ref = f"{device}/LLN0$DataSet{index}"
                index += 1
                if stream_id not in identifiers and not {stream_id, gocb_ref, dataset_ref} & references:
                    break
            while appid in appids:
                appid += 1
            if appid > 65535:
                raise ValueError("Нет свободных APPID.")
            stream = deepcopy(template)
            stream.update(stream_id=stream_id, publisher=device)
            goose = stream["goose"]
            goose.update(appid=appid, go_id=stream_id, gocb_ref=gocb_ref, dataset_ref=dataset_ref)
            timing = goose["timing"]
            period = group["period_ms"]
            timing["steady_interval_ms"] = period
            timing["tal_ms"] = max(timing["tal_ms"], period + 1)
            generated = generate(stream, group["counts"], mtu=mtu)
            generated["stream"]["goose"]["conf_rev"] = 1
            result.append(generated)
            appid += 1
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("stream")
    parser.add_argument("--output", type=Path, required=True)
    for kind in TYPES:
        parser.add_argument("--" + kind.lower(), type=int)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--mtu", type=int, default=1500)
    args = parser.parse_args()

    counts = {kind: getattr(args, kind.lower()) for kind in TYPES
              if getattr(args, kind.lower()) is not None}

    try:
        project = load_json(args.source)
        errors = validate(project)
        if errors:
            raise ValueError("\n".join(errors))
        if "streams" not in project:
            raise ValueError("Укажите конфигурацию проекта с общим списком потоков.")
        for index, stream in enumerate(project["streams"]):
            if stream["stream_id"] == args.stream:
                result = generate(stream, counts, seed=args.seed, mtu=args.mtu)
                project["streams"][index] = result["stream"]
                break
        else:
            raise ValueError(f"Поток не найден: {args.stream}")
        errors = validate(project)
        if errors:
            raise ValueError("\n".join(errors))
        with args.output.open("xb") as output:
            output.write(encoded(project))
        print(f"{args.output}: {sum(counts.values())} полей, "
              f"верхняя оценка кадра {result['frame_bytes_upper_bound']} Б")
    except (OSError, ValueError, TypeError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
