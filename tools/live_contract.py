"""Public live envelope of the pinned, fixed-destination background source."""
LEVELS = {p: p * 1000 for p in (0, 30, 60, 85, 95)}
L1_OVERHEAD_BYTES = 24
MAX_RATE_L2_KBPS = 95_000
L1_LIMIT_KBPS = 100_000
MATRIX_FRAME_BYTES = 1500
MIN_FRAME_BYTES, MAX_FRAME_BYTES = 60, 1518
PCP, VID = 0, 0
ETHERTYPE = "0x88b5"
DURATION_S_DEFAULT = 30
MIN_DURATION_S, MAX_DURATION_S = 1, 120
TBF_RATE_MBPS = 135


def specification():
    return {"levels": [{"percent": p, "rate_l2_kbps": rate} for p, rate in LEVELS.items()],
            "l1_overhead_bytes": L1_OVERHEAD_BYTES, "max_rate_l2_kbps": MAX_RATE_L2_KBPS,
            "l1_limit_kbps": L1_LIMIT_KBPS, "pcp": PCP, "vid": VID, "ethertype": ETHERTYPE,
            "frame_bytes_min": MIN_FRAME_BYTES, "frame_bytes_max": MAX_FRAME_BYTES,
            "matrix_frame_bytes": MATRIX_FRAME_BYTES, "frame_bytes_presets": [64, 256, 512, 1000, MATRIX_FRAME_BYTES],
            "duration_s_presets": [5, 15, DURATION_S_DEFAULT, 60], "duration_s_default": DURATION_S_DEFAULT,
            "duration_s_min": MIN_DURATION_S, "duration_s_max": MAX_DURATION_S,
            "tbf_rate_mbps": TBF_RATE_MBPS, "tbf_rate_bytes_per_sec": TBF_RATE_MBPS * 1_000_000 // 8,
            "tbf_editable": False}


def integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label}: требуется целое число в диапазоне {low}–{high}.")
    return value


def matrix_rate_kbps(percent):
    if type(percent) is not int or percent not in LEVELS:
        raise ValueError("Уровень отсутствует в контракте live.")
    return LEVELS[percent]


def max_allowed_l2_kbps(frame_bytes):
    integer(frame_bytes, MIN_FRAME_BYTES, MAX_FRAME_BYTES, "Длина кадра")
    return min(MAX_RATE_L2_KBPS, (L1_LIMIT_KBPS * frame_bytes - 1) // (frame_bytes + L1_OVERHEAD_BYTES))


def rate_l1_kbps(rate_kbps, frame_bytes):
    return rate_kbps * (frame_bytes + L1_OVERHEAD_BYTES) / frame_bytes


def validate_live(rate_kbps, frame_bytes, pcp, duration_s=DURATION_S_DEFAULT):
    integer(rate_kbps, 0, max_allowed_l2_kbps(frame_bytes), "Скорость L2, кбит/с")
    integer(pcp, PCP, PCP, "PCP фоновых кадров")
    integer(duration_s, MIN_DURATION_S, MAX_DURATION_S, "Длительность окна, с")


def default_profile():
    return {"rate_kbps": 0, "frame_bytes": MATRIX_FRAME_BYTES, "pcp": PCP,
            "duration_s": DURATION_S_DEFAULT, "tbf_mbps": TBF_RATE_MBPS}


def validate_profile(profile):
    if not isinstance(profile, dict) or set(profile) != set(default_profile()):
        raise ValueError("Проверьте состав параметров профиля bg-01.")
    if type(profile["tbf_mbps"]) is not int or profile["tbf_mbps"] != TBF_RATE_MBPS:
        raise ValueError(f"Закреплённый ELF допускает только TBF {TBF_RATE_MBPS} Мбит/с.")
    validate_live(profile["rate_kbps"], profile["frame_bytes"], profile["pcp"], profile["duration_s"])
    return dict(profile)
