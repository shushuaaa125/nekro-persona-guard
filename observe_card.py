"""观察台日报卡片渲染（手机宽度 440）。只做展示，不改数据。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from PIL import ImageDraw

from .render import THEMES, _bg, _font, _rr, _title_font

W = 440
PAD = 22
SCENES = (("private", "私聊"), ("group", "群聊"))
GRID = (
    ("multi", "多条轮", "%"),
    ("three", "恰好三条轮", "%"),
    ("dash", "破折号", "%"),
    ("contrast", "对仗", "%"),
    ("confirm", "确认腔", "%"),
    ("summary", "总结腔", "%"),
    ("question", "问句结尾", "%"),
    ("address", "称呼词", "%"),
    ("repeat", "完全重复", "%"),
    ("media", "仅媒体轮", "%"),
    ("coverage", "模型归因覆盖率", "%"),
)


def _fmt(v, unit: str) -> str:
    if v is None:
        return "—"
    if unit == "%":
        return f"{v:.1f}%"
    if unit == "字":
        return f"{v:.1f} 字"
    if unit == "条":
        return f"{v:.1f} 条"
    return str(v)


def render_observe_card(data: Dict[str, Any], out_path: Path, title_font: str = "smiley") -> Path:
    t = THEMES["dark"]
    scenes = data.get("scenes") or {}
    present = [(k, label) for k, label in SCENES if k in scenes] or list(SCENES)
    per_scene = 318
    header = 104 + (20 if data.get("limited") else 0)
    H = header + per_scene * len(present) + 130

    img = _bg(W, H, t)
    d = ImageDraw.Draw(img)
    f_title = _title_font(22, title_font)
    f_sub = _font(11)
    f_sec = _font(13, bold=True)
    f_small = _font(11)
    f_tiny = _font(10)
    f_val = _font(12, bold=True)

    def fit(s, font, maxw):
        s = str(s or "")
        if d.textlength(s, font=font) <= maxw:
            return s
        while s and d.textlength(s + "…", font=font) > maxw:
            s = s[:-1]
        return s + "…"

    y = 24
    d.text((PAD, y), "自然交互观察", font=f_title, fill=t["text"])
    d.text((W - PAD, y + 6), "日报", font=f_sub, fill=t["dim"], anchor="ra")
    y += 34
    date_txt = str(data.get("start", "") or "")
    if data.get("end") and data.get("end") != data.get("start"):
        date_txt += f" ~ {data.get('end')}"
    d.text((PAD, y), fit(date_txt + " · 只统计，不评判人格，也不改写回复", f_sub, W - PAD * 2), font=f_sub, fill=t["dim"])
    y += 24
    if data.get("limited"):
        d.text((PAD, y), "样本超过上限，本卡统计已截断", font=f_small, fill=t["warn"])
        y += 20
    y += 12

    gap = 10
    cw = (W - PAD * 2 - gap) // 2
    for key, label in present:
        sc = scenes.get(key) or {}
        now = sc.get("now") or {}
        d.rounded_rectangle((PAD, y + 2, PAD + 3, y + 14), radius=2, fill=t["accent"])
        d.text((PAD + 10, y - 1), label, font=f_sec, fill=t["dim"])
        right = f"文本 {int(now.get('n', 0) or 0)} · 轮次 {int(now.get('turns', 0) or 0)}"
        d.text((W - PAD, y), right, font=f_small, fill=t["dim"], anchor="ra")
        y += 28

        summary = f"平均句长 {_fmt(now.get('avg_len'), '字')} · 平均每轮 {_fmt(now.get('avg_parts'), '条')} 文本"
        d.text((PAD + 2, y), summary, font=f_small, fill=t["text"])
        y += 26

        for idx, (k, lab, unit) in enumerate(GRID):
            col, row = idx % 2, idx // 2
            x0 = PAD + col * (cw + gap)
            y0 = y + row * 34
            _rr(d, (x0, y0, x0 + cw, y0 + 30), 8, fill=t["card_alt"], outline=t["line"])
            d.text((x0 + 10, y0 + 7), lab, font=f_small, fill=t["dim"])
            val = now.get(k)
            color = t["text"] if val not in (None, 0) else t["dim"]
            d.text((x0 + cw - 10, y0 + 6), _fmt(val, unit), font=f_val, fill=color, anchor="ra")
        y += 34 * 6

        models = sc.get("models") or {}
        top = sorted(
            ((k, int((v or {}).get("n", 0) or 0)) for k, v in models.items()),
            key=lambda kv: -kv[1],
        )[:3]
        if top:
            mtxt = "模型：" + " · ".join(f"{fit(k, f_small, 90)} {n}" for k, n in top)
            d.text((PAD + 2, y), fit(mtxt, f_small, W - PAD * 2 - 4), font=f_small, fill=t["dim"])
        y += 24

        ref = sc.get("approved") or sc.get("history")
        if ref:
            ref_label = "认可基线" if sc.get("approved") else "历史参照"
            parts = [f"{lab} {_fmt(ref.get(k), '%')}" for k, lab, _u in (("dash", "破折号", "%"), ("contrast", "对仗", "%"), ("confirm", "确认腔", "%"))]
            d.text((PAD + 2, y), fit(ref_label + "：" + " · ".join(parts), f_small, W - PAD * 2 - 4), font=f_small, fill=t["dim"])
        y += 26 + 8

    d.line((PAD, y + 4, W - PAD, y + 4), fill=t["line"])
    d.rounded_rectangle((PAD, y + 17, PAD + 3, y + 29), radius=2, fill=t["accent"])
    d.text((PAD + 9, y + 13), "指标说明", font=_font(11, bold=True), fill=t["text"])
    d.text((W - PAD, y + 14), "只统计趋势，不是分数", font=f_tiny, fill=t["dim"], anchor="ra")
    legend = (
        "多条轮=一轮连发几条；恰好三条轮=一轮正好3条；对仗=不是…而是。",
        "破折号=——；确认腔=我记下了/这话我认；总结腔=总的来说/综上所述。",
        "仅媒体轮=只发图/语音；模型归因覆盖率=能核对到实际模型的比例。",
        "问句结尾=以问句收尾；称呼词=开头叫人；完全重复=和前面重复。",
    )
    ly = y + 36
    for line in legend:
        d.ellipse((PAD + 3, ly + 5, PAD + 6, ly + 8), fill=t["accent"])
        d.text((PAD + 13, ly), line, font=f_tiny, fill=t["dim"])
        ly += 16
    d.text((W // 2, H - 26), "人设哨兵 · 只统计，不干预回复", font=f_small, fill=t["dim"], anchor="ma")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    return out_path
