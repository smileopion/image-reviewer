#!/usr/bin/env python3
"""
Deterministic audit engine for the image-reviewer assistant.

Consumes an image observation manifest (structured JSON) or a free-text
description, scores six visual dimensions against the selected platform rubric,
maps a traffic tier, and returns a three-way verdict (pass / revise / reject).
The engine does not inspect pixels itself; the observation record comes from
the reviewer's visual inspection. The guard verdict is passed in as a hard gate.

Usage:
    python image_review_engine.py --json '{"subject":"车辆前脸","subject_clear":true}' --platform douyin
    python image_review_engine.py --file manifest.json --platform dongchedi --guard-verdict block
    python image_review_engine.py --text "竖版封面，主体居中清晰，标题不压脸" --platform xiaohongshu
"""

import argparse
import json
import re
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
RUBRIC_PATH = SKILL_DIR / "assets" / "platform_rubric.json"

PLATFORM_ALIASES = {
    "抖音": "douyin", "douyin": "douyin", "dy": "douyin",
    "视频号": "shipinhao", "shipinhao": "shipinhao", "sph": "shipinhao",
    "小红书": "xiaohongshu", "xiaohongshu": "xhs", "xhs": "xiaohongshu", "红书": "xiaohongshu",
    "b站": "bilibili", "B站": "bilibili", "bilibili": "bilibili", "哔哩": "bilibili",
    "懂车帝": "dongchedi", "dongchedi": "dongchedi", "懂车": "dongchedi",
}

CLEAR_MARKERS = ["清晰", "居中", "完整", "突出", "对焦准"]
CLUTTER_MARKERS = ["杂乱", "路人", "杂物", "店招", "干扰"]
OVERLAP_MARKERS = ["压头", "遮脸", "遮挡", "压住主体", "压字"]
QUALITY_LOW_MARKERS = ["模糊", "过曝", "欠曝", "噪点", "糊边", "偏色", "变形", "水印"]
TITLE_MARKERS = ["标题", "文字", "封面字", "字幕"]
ASPECT_PATTERNS = ["3:4", "16:9", "9:16", "1:1", "4:3"]


def load_rubric() -> dict:
    return json.loads(RUBRIC_PATH.read_text(encoding="utf-8"))


def resolve_platform(name: str, rubric: dict) -> str:
    key = (name or "").strip().lower()
    alias = PLATFORM_ALIASES.get(key) or PLATFORM_ALIASES.get((name or "").strip())
    if alias in rubric["platforms"]:
        return alias
    if key in rubric["platforms"]:
        return key
    return "generic"


def _as_bool(value, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "yes", "是", "清晰", "干净"}


def parse_manifest(text: str) -> dict:
    """Accept structured JSON; fall back to an empty record for free text."""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            return loaded
    except json.JSONDecodeError:
        pass
    return {"_free_text": text}


def extract_profile(manifest: dict, platform_cfg: dict) -> dict:
    free = manifest.get("_free_text", "") or ""
    topic = " ".join(str(manifest.get(k, "")) for k in ("subject", "background", "title", "notes", "topic"))
    blob = " ".join([free, topic])

    aspect = str(manifest.get("aspect", "")).strip()
    if not aspect:
        for pat in ASPECT_PATTERNS:
            if pat in blob:
                aspect = pat
                break

    audience_hits = [w for w in platform_cfg.get("audience_keywords", []) if w in blob]
    aspect_match = aspect in platform_cfg["expected_aspects"] if aspect else None

    return {
        "subject": str(manifest.get("subject", "")).strip(),
        "subject_clear": _as_bool(manifest.get("subject_clear"), None),
        "subject_count": manifest.get("subject_count"),
        "balanced": _as_bool(manifest.get("balanced"), None),
        "background_clean": _as_bool(manifest.get("background_clean"), None),
        "title": str(manifest.get("title", "")).strip(),
        "title_clear": _as_bool(manifest.get("title_clear"), None),
        "title_overlaps": _as_bool(manifest.get("title_overlaps"), None),
        "quality": str(manifest.get("quality", "")).strip().lower(),
        "has_watermark": _as_bool(manifest.get("has_watermark"), False),
        "aspect": aspect,
        "aspect_match": aspect_match,
        "audience_hits": audience_hits,
        "free_text": free,
        "signals": {
            "clear": [w for w in CLEAR_MARKERS if w in blob],
            "clutter": [w for w in CLUTTER_MARKERS if w in blob],
            "overlap": [w for w in OVERLAP_MARKERS if w in blob],
            "quality_low": [w for w in QUALITY_LOW_MARKERS if w in blob],
            "title": [w for w in TITLE_MARKERS if w in blob],
        },
    }


def score_dimensions(profile: dict, platform_cfg: dict) -> dict:
    scores: dict[str, dict] = {}
    s = profile["signals"]

    # subject
    if profile["subject_clear"] is True or s["clear"]:
        scores["subject"] = {"score": 82, "note": "主体轮廓完整、位置明确，一眼可辨"}
    elif profile["subject_clear"] is False:
        scores["subject"] = {"score": 50, "note": "主体偏小、被遮挡或裁切残缺"}
    else:
        scores["subject"] = {"score": 66, "note": "主体可见，但突出程度一般，证据不足时保守判断"}

    # composition
    if profile["balanced"] is True and profile["aspect_match"] is not False:
        scores["composition"] = {"score": 80, "note": "布局平衡，画幅与平台习惯一致"}
    elif profile["balanced"] is False:
        scores["composition"] = {"score": 55, "note": "画面重心失衡或元素拥挤"}
    elif profile["aspect_match"] is False:
        scores["composition"] = {"score": 58, "note": f"画幅 {profile['aspect']} 与平台常见画幅不符"}
    else:
        scores["composition"] = {"score": 66, "note": "构图基本成立，主次与留白可再优化"}

    # background
    if profile["background_clean"] is True or not s["clutter"]:
        scores["background"] = {"score": 80, "note": "背景干净或有氛围，不抢主体"}
    elif profile["background_clean"] is False or s["clutter"]:
        scores["background"] = {"score": 52, "note": f"背景存在干扰：{', '.join(s['clutter']) or '杂物/路人'}"}
    else:
        scores["background"] = {"score": 66, "note": "背景一般，需确认是否有多余入镜物"}

    # title
    has_title = bool(profile["title"]) or bool(s["title"])
    if has_title and profile["title_clear"] is not False and profile["title_overlaps"] is not True and not s["overlap"]:
        scores["title"] = {"score": 80, "note": "标题清晰可读，位于留白区，不压主体"}
    elif has_title and (profile["title_overlaps"] is True or s["overlap"] or profile["title_clear"] is False):
        scores["title"] = {"score": 58, "note": "标题压主体/压头遮脸，或文字模糊重影"}
    elif not has_title:
        scores["title"] = {"score": 52, "note": "缺少封面标题，首屏信息不足"}
    else:
        scores["title"] = {"score": 66, "note": "有标题，但排版或可读性待加强"}

    # quality
    low = profile["quality"] in {"low", "blur", "bad"} or profile["has_watermark"] or s["quality_low"]
    if profile["quality"] == "high" or (not low and not s["quality_low"]):
        scores["quality"] = {"score": 82, "note": "对焦清晰，光线曝光与色彩正常"}
    elif low:
        scores["quality"] = {"score": 50, "note": f"画质问题：{', '.join(s['quality_low']) or '模糊/水印/曝光异常'}"}
    else:
        scores["quality"] = {"score": 68, "note": "画质可用，个别细节或光线可提升"}

    # fit
    kw = platform_cfg.get("audience_keywords", [])
    aspect_bonus = profile["aspect_match"] is True
    if not kw:
        scores["fit"] = {"score": 72, "note": "通用平台，按均衡口径判断"}
    elif len(profile["audience_hits"]) >= 2 and aspect_bonus is not False:
        scores["fit"] = {"score": 80, "note": f"垂类/受众词命中：{', '.join(profile['audience_hits'])}"}
    elif len(profile["audience_hits"]) == 1:
        scores["fit"] = {"score": 64, "note": "受众词命中较少，人群贴合度待加强"}
    else:
        scores["fit"] = {"score": 50, "note": "未见该平台受众/垂类关键词，存在人群错位风险"}

    return scores


def composite_score(scores: dict, weights: dict) -> float:
    total = sum(scores[d]["score"] * weights[d] for d in weights)
    return round(total, 1)


def tier_for(composite: float, tiers: list[dict]) -> dict:
    for tier in tiers:
        if composite >= tier["min"]:
            return tier
    return tiers[-1]


def decide(composite: float, scores: dict, rubric: dict, guard_verdict: str) -> tuple[str, list[str]]:
    d = rubric["decision"]
    blockers: list[str] = []
    if scores["subject"]["score"] < 60:
        blockers.append("主体不突出，第一眼看不出拍的是什么")
    if scores["composition"]["score"] < 60:
        blockers.append("构图失衡或画幅与平台不符")
    if scores["background"]["score"] < 60:
        blockers.append("背景杂乱，干扰主体")
    if scores["title"]["score"] < 60:
        blockers.append("封面标题缺失或压主体/压头遮脸")
    if scores["quality"]["score"] < 60:
        blockers.append("画质技术不达标（模糊/曝光/水印等）")
    if scores["fit"]["score"] < 55:
        blockers.append("平台/人群契合不足，存在错位风险")

    if guard_verdict == "block":
        return "reject", ["命中合规硬伤，按守卫结论打回，不做流量美化"] + blockers
    if composite < d["reject_below"]:
        return "reject", blockers or ["综合分低于打回阈值，自然流量风险高"]
    if composite < d["pass_min"]:
        return "revise", blockers or ["综合分处于观察区间，需针对性优化"]
    if blockers:
        return "revise", blockers
    return "pass", []


def review(text: str, platform: str, guard_verdict: str = "pass") -> dict:
    rubric = load_rubric()
    plat_key = resolve_platform(platform, rubric)
    plat_cfg = rubric["platforms"][plat_key]
    manifest = parse_manifest(text)
    profile = extract_profile(manifest, plat_cfg)
    scores = score_dimensions(profile, plat_cfg)
    composite = composite_score(scores, plat_cfg["weights"])
    tier = tier_for(composite, rubric["tiers"])
    verdict, blockers = decide(composite, scores, rubric, guard_verdict)

    strengths = [f"{dim}: {scores[dim]['note']}" for dim in scores if scores[dim]["score"] >= 78]
    suggestions = _suggestions(scores, plat_key)

    return {
        "platform": plat_key,
        "platform_label": plat_cfg["label"],
        "composite": composite,
        "tier": tier["id"],
        "tier_label": tier["label"],
        "verdict": verdict,
        "dimensions": scores,
        "strengths": strengths,
        "blockers": blockers,
        "suggestions": suggestions,
        "profile": profile,
        "disclaimer": "档位与分数为基于画面要素的预估倾向，不代表真实曝光或流量保证。",
    }


def _suggestions(scores: dict, plat_key: str) -> list[str]:
    tips = []
    if scores["subject"]["score"] < 60:
        tips.append("放大或居中主体，补全轮廓，裁掉多余边缘，让核心对象一眼可见")
    if scores["composition"]["score"] < 60:
        tips.append("调整主次与留白，按平台常见画幅重排构图")
    if scores["background"]["score"] < 60:
        tips.append("清理背景杂物/路人/店招，或换更贴合主题的干净场景")
    if scores["title"]["score"] < 60:
        tips.append("把标题移到留白区，避免压头遮脸；保证字号与清晰度，文案与内容一致")
    if scores["quality"]["score"] < 60:
        tips.append("更换清晰原图，校正曝光/色彩，去除水印与糊边")
    if scores["fit"]["score"] < 60:
        tips.append(f"补足{plat_key}受众关心的话题与视觉元素，或考虑更换更匹配的平台")
    return tips


def main() -> int:
    parser = argparse.ArgumentParser(description="Image-reviewer audit engine")
    parser.add_argument("--text", help="Observation manifest JSON or free-text description")
    parser.add_argument("--file", help="File containing the manifest / description")
    parser.add_argument("--platform", default="generic", help="Target platform key or label")
    parser.add_argument("--guard-verdict", default="pass",
                        choices=["pass", "review", "block", "error"])
    args = parser.parse_args()

    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text
    else:
        text = sys.stdin.read()

    report = review(text, args.platform, args.guard_verdict)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
