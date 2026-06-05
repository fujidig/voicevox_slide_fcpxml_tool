#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
voicevox_slides_fcpxml_v3.py

TSV台本を読み込み、VOICEVOX Engine REST APIでWAVを生成し、
スライド画像と音声を配置した FCPXML / EDL / manifest.csv を出力します。

主な仕様:
- 1つのスライドに複数音声を配置可能
- 同じ slide の音声は order 順に配置
- スライド画像は、そのスライド内の音声合計尺ぶん表示
- FCPXMLでは、primary storylineに1本のgapを置き、その上にスライド画像、
  下に音声クリップを接続する構造で出力
- タイムライン上のoffset/durationはフレーム境界に丸める
- デフォルトでVOICEVOX生成WAVをフレーム境界まで無音パディングし、
  Final Cut Proでの「edit frame boundary」系のズレを避ける

必要:
    pip install requests

VOICEVOX:
    VOICEVOX EditorまたはVOICEVOX Engineを起動し、
    http://127.0.0.1:50021 にアクセスできる状態にしてください。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import shutil
import sys
import wave
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests


IMAGE_EXTS = [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"]

QUERY_FLOAT_FIELDS = [
    "speedScale",
    "pitchScale",
    "intonationScale",
    "volumeScale",
    "prePhonemeLength",
    "postPhonemeLength",
]
QUERY_INT_FIELDS = ["outputSamplingRate"]
QUERY_BOOL_FIELDS = ["outputStereo", "enableInterrogativeUpspeak"]


@dataclass
class Segment:
    row_no: int
    slide: str
    order: int
    text: str
    speaker: int
    image: Optional[str] = None
    pause_before: float = 0.0
    pause_after: float = 0.0
    overrides: Dict[str, Any] = field(default_factory=dict)

    audio_path: Optional[Path] = None
    query_path: Optional[Path] = None

    wav_samples: int = 0
    wav_rate: int = 0
    wav_channels: int = 0
    wav_sampwidth: int = 0

    duration_frames: int = 0
    start_frame: int = 0
    end_frame: int = 0


def natural_key(x: Any) -> list:
    return [int(s) if s.isdigit() else s.lower() for s in re.split(r"(\d+)", str(x))]


def parse_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    s = str(value).strip().lower()
    if s == "":
        return None
    if s in {"1", "true", "yes", "y", "on", "はい", "有効"}:
        return True
    if s in {"0", "false", "no", "n", "off", "いいえ", "無効"}:
        return False
    raise ValueError(f"boolとして読めません: {value!r}")


def parse_float(value: Any, default: float = 0.0) -> float:
    s = "" if value is None else str(value).strip()
    return default if s == "" else float(s)


def parse_int(value: Any, default: int) -> int:
    s = "" if value is None else str(value).strip()
    return default if s == "" else int(float(s))


def parse_fps(value: str) -> Fraction:
    """
    FCPXMLは rational seconds を使うのでFPSもFractionで保持する。
    代表的な小数表記はNTSC系の正確なFractionに変換する。
    """
    s = str(value).strip()
    if "/" in s:
        return Fraction(s)

    f = float(s)
    known = {
        "23.976": Fraction(24000, 1001),
        "23.98": Fraction(24000, 1001),
        "29.97": Fraction(30000, 1001),
        "59.94": Fraction(60000, 1001),
    }
    if s in known:
        return known[s]

    # 30, 25, 60 のような整数FPS
    if abs(f - round(f)) < 1e-9:
        return Fraction(int(round(f)), 1)

    # その他の小数は文字列からFraction化
    return Fraction(s)


def ceil_fraction(fr: Fraction) -> int:
    return (fr.numerator + fr.denominator - 1) // fr.denominator


def frames_to_time(frames: int, fps: Fraction) -> str:
    """
    FCPXMLのtime属性用。
    例:
      30fpsで60frames -> 2s
      29.97fpsで1frame -> 1001/30000s
    """
    if frames == 0:
        return "0s"
    seconds = Fraction(frames, 1) / fps
    if seconds.denominator == 1:
        return f"{seconds.numerator}s"
    return f"{seconds.numerator}/{seconds.denominator}s"


def fraction_seconds_to_time(seconds: Fraction) -> str:
    if seconds == 0:
        return "0s"
    if seconds.denominator == 1:
        return f"{seconds.numerator}s"
    return f"{seconds.numerator}/{seconds.denominator}s"


def seconds_to_frames(seconds: float, fps: Fraction) -> int:
    if seconds <= 0:
        return 0
    return ceil_fraction(Fraction(str(seconds)) * fps)


def frames_to_tc(frames: int, fps_int_for_edl: int) -> str:
    """
    EDL用のNon-Drop Frame timecode。
    EDLは整数fps前提で出力する。FCPXML側はFraction FPS対応。
    """
    h = frames // (fps_int_for_edl * 3600)
    frames %= fps_int_for_edl * 3600
    m = frames // (fps_int_for_edl * 60)
    frames %= fps_int_for_edl * 60
    s = frames // fps_int_for_edl
    f = frames % fps_int_for_edl
    return f"{h:02}:{m:02}:{s:02}:{f:02}"


def safe_filename(text: str, limit: int = 24) -> str:
    s = re.sub(r"[^\w\-ぁ-んァ-ヶ一-龠]+", "_", text, flags=re.UNICODE)
    s = re.sub(r"_+", "_", s).strip("_")
    return (s or "line")[:limit]


def get_wav_info(path: Path) -> Tuple[int, int, int, int]:
    with wave.open(str(path), "rb") as w:
        return w.getnframes(), w.getframerate(), w.getnchannels(), w.getsampwidth()


def wav_duration_fraction(samples: int, rate: int) -> Fraction:
    return Fraction(samples, rate)


def wav_duration_frames(samples: int, rate: int, fps: Fraction) -> int:
    return ceil_fraction(Fraction(samples, rate) * fps)


def pad_wav_to_frame_boundary(path: Path, fps: Fraction) -> Tuple[int, int, int, int, int]:
    """
    WAV末尾に無音を足して、少なくとも映像フレーム境界まで届くようにする。
    戻り値:
      samples, rate, channels, sampwidth, duration_frames
    """
    with wave.open(str(path), "rb") as r:
        params = r.getparams()
        raw = r.readframes(r.getnframes())

    samples = params.nframes
    rate = params.framerate
    channels = params.nchannels
    sampwidth = params.sampwidth

    video_frames = wav_duration_frames(samples, rate, fps)
    target_seconds = Fraction(video_frames, 1) / fps
    target_samples = ceil_fraction(target_seconds * rate)

    if target_samples > samples:
        missing = target_samples - samples
        silence = b"\x00" * missing * channels * sampwidth
        backup = path.with_suffix(path.suffix + ".bak")
        if not backup.exists():
            shutil.copy2(path, backup)
        with wave.open(str(path), "wb") as w:
            w.setparams(params)
            w.writeframes(raw + silence)
        samples = target_samples

    return samples, rate, channels, sampwidth, video_frames


def read_tsv(path: Path, default_speaker: int) -> List[Segment]:
    """
    必須列:
        slide, text

    任意列:
        order, speaker, image, pause_before, pause_after,
        speedScale, pitchScale, intonationScale, volumeScale,
        prePhonemeLength, postPhonemeLength,
        outputSamplingRate, outputStereo, enableInterrogativeUpspeak
    """
    lines = [
        line for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not lines:
        raise ValueError("台本TSVが空です。")

    reader = csv.DictReader(lines, delimiter="\t")
    if not reader.fieldnames:
        raise ValueError("TSVヘッダーがありません。")

    fields = {f.strip() for f in reader.fieldnames}
    missing = {"slide", "text"} - fields
    if missing:
        raise ValueError(f"必須列がありません: {', '.join(sorted(missing))}")

    segments: List[Segment] = []
    for row_no, row in enumerate(reader, start=2):
        row = {
            str(k).strip(): (v.strip() if isinstance(v, str) else v)
            for k, v in row.items()
            if k is not None
        }

        text = (row.get("text") or "").strip()
        if not text:
            continue

        slide = str(row.get("slide", "")).strip()
        if not slide:
            raise ValueError(f"{row_no}行目: slideが空です。")

        overrides: Dict[str, Any] = {}
        for name in QUERY_FLOAT_FIELDS:
            if row.get(name, "") != "":
                overrides[name] = float(row[name])
        for name in QUERY_INT_FIELDS:
            if row.get(name, "") != "":
                overrides[name] = int(float(row[name]))
        for name in QUERY_BOOL_FIELDS:
            if row.get(name, "") != "":
                b = parse_bool(row[name])
                if b is not None:
                    overrides[name] = b

        segments.append(
            Segment(
                row_no=row_no,
                slide=slide,
                order=parse_int(row.get("order"), len(segments) + 1),
                text=text,
                speaker=parse_int(row.get("speaker"), default_speaker),
                image=(row.get("image") or "").strip() or None,
                pause_before=parse_float(row.get("pause_before"), 0.0),
                pause_after=parse_float(row.get("pause_after"), 0.0),
                overrides=overrides,
            )
        )

    segments.sort(key=lambda s: (natural_key(s.slide), s.order, s.row_no))
    return segments


def check_voicevox(base_url: str) -> None:
    url = base_url.rstrip("/") + "/version"
    r = requests.get(url, timeout=5)
    r.raise_for_status()
    print(f"[OK] VOICEVOX Engine: {base_url} version={r.text.strip()}")


def synthesize_voicevox(
    base_url: str,
    text: str,
    speaker: int,
    wav_path: Path,
    query_path: Path,
    overrides: Dict[str, Any],
    force: bool = False,
) -> None:
    if wav_path.exists() and not force:
        return

    base_url = base_url.rstrip("/")

    q = requests.post(
        base_url + "/audio_query",
        params={"text": text, "speaker": speaker},
        timeout=120,
    )
    q.raise_for_status()
    audio_query = q.json()

    for key, value in overrides.items():
        if key in audio_query:
            audio_query[key] = value
        else:
            print(f"[WARN] audio_queryにない項目を無視しました: {key}", file=sys.stderr)

    query_path.parent.mkdir(parents=True, exist_ok=True)
    query_path.write_text(json.dumps(audio_query, ensure_ascii=False, indent=2), encoding="utf-8")

    s = requests.post(
        base_url + "/synthesis",
        params={"speaker": speaker},
        data=json.dumps(audio_query, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        timeout=120,
    )
    s.raise_for_status()

    wav_path.parent.mkdir(parents=True, exist_ok=True)
    wav_path.write_bytes(s.content)


def segment_hash(seg: Segment) -> str:
    payload = {
        "slide": seg.slide,
        "order": seg.order,
        "text": seg.text,
        "speaker": seg.speaker,
        "overrides": seg.overrides,
    }
    return hashlib.sha1(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:10]


def find_image(slides_dir: Path, slide: str, explicit: Optional[str]) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.is_absolute():
            p = slides_dir / p
        if p.exists():
            return p
        raise FileNotFoundError(f"指定画像が見つかりません: {p}")

    stems = [str(slide)]
    try:
        n = int(str(slide))
        stems += [
            f"{n:03}",
            f"slide_{n:03}",
            f"slide-{n:03}",
            f"slide{n:03}",
            f"slide_{n}",
            f"slide-{n}",
        ]
    except ValueError:
        stems += [f"slide_{slide}", f"slide-{slide}"]

    for stem in stems:
        for ext in IMAGE_EXTS:
            p = slides_dir / f"{stem}{ext}"
            if p.exists():
                return p

    try:
        n = int(str(slide))
        images = sorted(
            [p for p in slides_dir.iterdir() if p.suffix.lower() in IMAGE_EXTS],
            key=natural_key,
        )
        if 1 <= n <= len(images):
            return images[n - 1]
    except Exception:
        pass

    raise FileNotFoundError(
        f"slide={slide!r} に対応する画像が見つかりません。"
        " image列で指定するか、slide_001.png のような名前で置いてください。"
    )


def grouped_by_slide(segments: List[Segment]) -> List[Tuple[str, List[Segment]]]:
    result: Dict[str, List[Segment]] = {}
    for seg in segments:
        result.setdefault(seg.slide, []).append(seg)
    return sorted(result.items(), key=lambda x: natural_key(x[0]))


def calc_timeline_positions(segments: List[Segment], fps: Fraction) -> Dict[str, Tuple[int, int]]:
    """
    各Segmentのstart/endをフレーム単位で設定し、
    slideごとのstart/endを返す。
    """
    slide_ranges: Dict[str, Tuple[int, int]] = {}
    timeline_frame = 0

    for slide, segs in grouped_by_slide(segments):
        slide_start = timeline_frame
        cursor = slide_start

        for seg in segs:
            cursor += seconds_to_frames(seg.pause_before, fps)
            seg.start_frame = cursor
            seg.end_frame = cursor + seg.duration_frames
            cursor = seg.end_frame + seconds_to_frames(seg.pause_after, fps)

        slide_end = cursor
        slide_ranges[slide] = (slide_start, slide_end)
        timeline_frame = slide_end

    return slide_ranges


def total_timeline_frames(slide_ranges: Dict[str, Tuple[int, int]]) -> int:
    if not slide_ranges:
        return 0
    return max(end for _, end in slide_ranges.values())


def make_xml_id(n: int) -> str:
    return f"r{n}"


def asset_uid(path: Path) -> str:
    return hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest().upper()


def indent_xml(elem: ET.Element, level: int = 0) -> None:
    """
    Python 3.8+のET.indentを使わない簡易インデント。
    """
    i = "\n" + level * "  "
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = i + "  "
        for child in elem:
            indent_xml(child, level + 1)
        if not child.tail or not child.tail.strip():
            child.tail = i
    if level and (not elem.tail or not elem.tail.strip()):
        elem.tail = i


def write_fcpxml(
    fcpxml_path: Path,
    segments: List[Segment],
    slides_dir: Path,
    fps: Fraction,
    width: int,
    height: int,
    project_name: str,
    event_name: str,
    fcpxml_version: str,
) -> None:
    """
    FCPXML構成:
      resources
        format
        image assets
        audio assets
      library
        event
          project
            sequence
              spine
                gap duration=全体尺
                  画像asset-clip lane=1
                  音声asset-clip lane=-1
    """
    slide_ranges = calc_timeline_positions(segments, fps)
    total_frames = total_timeline_frames(slide_ranges)

    fcpxml = ET.Element("fcpxml", {"version": fcpxml_version})
    resources = ET.SubElement(fcpxml, "resources")

    next_id = 1
    format_id = make_xml_id(next_id)
    next_id += 1

    # nameは参考情報。frameDurationが実質的に重要。
    ET.SubElement(
        resources,
        "format",
        {
            "id": format_id,
            "name": f"FFVideoFormat{height}p",
            "frameDuration": frames_to_time(1, fps),
            "width": str(width),
            "height": str(height),
            "colorSpace": "1-1-1 (Rec. 709)",
        },
    )

    # image assets: slideごとに1回だけ登録
    image_asset_ids: Dict[str, str] = {}
    image_paths: Dict[str, Path] = {}
    for slide, segs in grouped_by_slide(segments):
        img = find_image(slides_dir, slide, segs[0].image)
        image_paths[slide] = img
        rid = make_xml_id(next_id)
        next_id += 1
        image_asset_ids[slide] = rid
        ET.SubElement(
            resources,
            "asset",
            {
                "id": rid,
                "name": img.name,
                "uid": asset_uid(img),
                "src": img.resolve().as_uri(),
                "start": "0s",
                "duration": "0s",
                "hasVideo": "1",
                "format": format_id,
                "videoSources": "1",
            },
        )

    # audio assets: segmentごとに登録
    audio_asset_ids: Dict[int, str] = {}
    for idx, seg in enumerate(segments, start=1):
        if seg.audio_path is None:
            raise ValueError("audio_pathが未設定です。")
        rid = make_xml_id(next_id)
        next_id += 1
        audio_asset_ids[idx] = rid

        source_duration = fraction_seconds_to_time(wav_duration_fraction(seg.wav_samples, seg.wav_rate))
        ET.SubElement(
            resources,
            "asset",
            {
                "id": rid,
                "name": seg.audio_path.name,
                "uid": asset_uid(seg.audio_path),
                "src": seg.audio_path.resolve().as_uri(),
                "start": "0s",
                "duration": source_duration,
                "hasAudio": "1",
                "audioSources": "1",
                "audioChannels": str(seg.wav_channels),
                "audioRate": str(seg.wav_rate),
            },
        )

    library = ET.SubElement(fcpxml, "library")
    event = ET.SubElement(library, "event", {"name": event_name})
    project = ET.SubElement(event, "project", {"name": project_name})
    sequence = ET.SubElement(
        project,
        "sequence",
        {
            "format": format_id,
            "duration": frames_to_time(total_frames, fps),
            "tcStart": "0s",
            "tcFormat": "NDF",
            "audioLayout": "stereo",
        },
    )
    spine = ET.SubElement(sequence, "spine")
    gap = ET.SubElement(
        spine,
        "gap",
        {
            "name": "Timeline",
            "offset": "0s",
            "start": "0s",
            "duration": frames_to_time(total_frames, fps),
        },
    )

    # image clips
    for slide, segs in grouped_by_slide(segments):
        start, end = slide_ranges[slide]
        img = image_paths[slide]
        ET.SubElement(
            gap,
            "asset-clip",
            {
                "name": img.name,
                "lane": "1",
                "offset": frames_to_time(start, fps),
                "ref": image_asset_ids[slide],
                "start": "0s",
                "duration": frames_to_time(end - start, fps),
                "format": format_id,
                "videoRole": "video",
            },
        )

    # audio clips
    for idx, seg in enumerate(segments, start=1):
        assert seg.audio_path is not None
        ET.SubElement(
            gap,
            "asset-clip",
            {
                "name": seg.audio_path.name,
                "lane": "-1",
                "offset": frames_to_time(seg.start_frame, fps),
                "ref": audio_asset_ids[idx],
                "start": "0s",
                "duration": frames_to_time(seg.duration_frames, fps),
                "audioRole": "dialogue",
            },
        )

    indent_xml(fcpxml)
    xml_body = ET.tostring(fcpxml, encoding="unicode")
    xml_text = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + xml_body + "\n"

    fcpxml_path.parent.mkdir(parents=True, exist_ok=True)
    fcpxml_path.write_text(xml_text, encoding="utf-8")


def reel(prefix: str, number: int) -> str:
    return f"{prefix}{number:03}"[:8]


def write_edl(
    edl_path: Path,
    segments: List[Segment],
    slides_dir: Path,
    fps: Fraction,
) -> None:
    """
    補助用EDL。整数fpsとして処理できる場合に使う。
    fractional fpsの場合は最も近い整数でNDF出力するため、FCPXMLを主に使ってください。
    """
    fps_int = int(round(float(fps)))
    slide_ranges = calc_timeline_positions(segments, fps)

    lines = [
        "TITLE: VOICEVOX_SLIDES",
        "FCM: NON-DROP FRAME",
        "",
    ]

    event_no = 1

    for slide_index, (slide, segs) in enumerate(grouped_by_slide(segments), start=1):
        image_path = find_image(slides_dir, slide, segs[0].image)
        slide_start, slide_end = slide_ranges[slide]
        slide_frames = slide_end - slide_start

        lines.append(
            f"{event_no:03}  {reel('V', slide_index):<8} V     C        "
            f"{frames_to_tc(0, fps_int)} {frames_to_tc(slide_frames, fps_int)} "
            f"{frames_to_tc(slide_start, fps_int)} {frames_to_tc(slide_end, fps_int)}"
        )
        lines.append(f"* FROM CLIP NAME: {image_path.name}")
        lines.append(f"* COMMENT: SLIDE={slide}")
        lines.append(f"* COMMENT: SLIDE_PATH={image_path.resolve()}")
        lines.append("")
        event_no += 1

        for seg in segs:
            if seg.audio_path is None:
                raise ValueError("audio_pathが未設定です。")

            lines.append(
                f"{event_no:03}  {reel('A', event_no):<8} A     C        "
                f"{frames_to_tc(0, fps_int)} {frames_to_tc(seg.duration_frames, fps_int)} "
                f"{frames_to_tc(seg.start_frame, fps_int)} {frames_to_tc(seg.end_frame, fps_int)}"
            )
            lines.append(f"* FROM CLIP NAME: {seg.audio_path.name}")
            lines.append(f"* COMMENT: SLIDE={slide}")
            lines.append(f"* COMMENT: TEXT={seg.text[:120]}")
            lines.append(f"* COMMENT: AUDIO_PATH={seg.audio_path.resolve()}")
            lines.append("")
            event_no += 1

    edl_path.parent.mkdir(parents=True, exist_ok=True)
    edl_path.write_text("\n".join(lines), encoding="utf-8")


def write_manifest(path: Path, segments: List[Segment], slides_dir: Path, fps: Fraction) -> None:
    calc_timeline_positions(segments, fps)

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "slide",
                "order",
                "speaker",
                "image_path",
                "audio_path",
                "audio_samples",
                "audio_rate",
                "duration_frames",
                "duration_time",
                "start_time",
                "end_time",
                "text",
            ],
        )
        w.writeheader()

        for seg in segments:
            image_path = find_image(slides_dir, seg.slide, seg.image)
            w.writerow(
                {
                    "slide": seg.slide,
                    "order": seg.order,
                    "speaker": seg.speaker,
                    "image_path": str(image_path.resolve()),
                    "audio_path": str(seg.audio_path.resolve() if seg.audio_path else ""),
                    "audio_samples": seg.wav_samples,
                    "audio_rate": seg.wav_rate,
                    "duration_frames": seg.duration_frames,
                    "duration_time": frames_to_time(seg.duration_frames, fps),
                    "start_time": frames_to_time(seg.start_frame, fps),
                    "end_time": frames_to_time(seg.end_frame, fps),
                    "text": seg.text,
                }
            )


def main() -> None:
    p = argparse.ArgumentParser(
        description="VOICEVOXで台本をWAV化し、スライド画像+複数音声のFCPXML/EDLを生成します。"
    )
    p.add_argument("--script", required=True, help="台本TSV。必須列: slide, text")
    p.add_argument("--slides", required=True, help="スライド画像フォルダ")
    p.add_argument("--outdir", default="build", help="出力フォルダ")
    p.add_argument("--voicevox", default="http://127.0.0.1:50021", help="VOICEVOX Engine URL")
    p.add_argument("--default-speaker", type=int, default=1, help="speaker列が空の場合の話者ID")
    p.add_argument("--fps", default="30", help="例: 30, 25, 29.97, 30000/1001")
    p.add_argument("--width", type=int, default=1920, help="FCPXML sequence width")
    p.add_argument("--height", type=int, default=1080, help="FCPXML sequence height")
    p.add_argument("--project-name", default="VOICEVOX_SLIDES", help="FCPXML project name")
    p.add_argument("--event-name", default="VOICEVOX_SLIDES", help="FCPXML event name")
    p.add_argument("--fcpxml-version", default="1.10", help="FCPXML version. 例: 1.10, 1.11")
    p.add_argument("--force", action="store_true", help="生成済みWAVも再生成する")
    p.add_argument("--no-check", action="store_true", help="VOICEVOX接続確認をスキップ")
    p.add_argument("--no-audio-pad", action="store_true", help="WAVのフレーム境界パディングを無効化")
    p.add_argument("--no-edl", action="store_true", help="補助EDLを出力しない")
    args = p.parse_args()

    script_path = Path(args.script)
    slides_dir = Path(args.slides)
    outdir = Path(args.outdir)
    fps = parse_fps(args.fps)

    if not script_path.exists():
        raise FileNotFoundError(script_path)
    if not slides_dir.exists():
        raise FileNotFoundError(slides_dir)

    if not args.no_check:
        check_voicevox(args.voicevox)

    segments = read_tsv(script_path, args.default_speaker)
    if not segments:
        raise ValueError("有効な台本行がありません。")

    audio_dir = outdir / "audio"
    query_dir = outdir / "queries"

    print(f"[INFO] 台本行数: {len(segments)}")
    print(f"[INFO] FPS: {fps} frameDuration={frames_to_time(1, fps)}")

    for i, seg in enumerate(segments, start=1):
        h = segment_hash(seg)
        slide_name = safe_filename(str(seg.slide), 10)
        text_name = safe_filename(seg.text, 18)

        wav_path = audio_dir / f"slide_{slide_name}_order_{seg.order:03}_{h}_{text_name}.wav"
        query_path = query_dir / f"slide_{slide_name}_order_{seg.order:03}_{h}.json"

        print(
            f"[VOICEVOX] {i}/{len(segments)} "
            f"slide={seg.slide} order={seg.order} speaker={seg.speaker}"
        )

        synthesize_voicevox(
            base_url=args.voicevox,
            text=seg.text,
            speaker=seg.speaker,
            wav_path=wav_path,
            query_path=query_path,
            overrides=seg.overrides,
            force=args.force,
        )

        if args.no_audio_pad:
            samples, rate, channels, sampwidth = get_wav_info(wav_path)
            duration_frames = wav_duration_frames(samples, rate, fps)
        else:
            samples, rate, channels, sampwidth, duration_frames = pad_wav_to_frame_boundary(wav_path, fps)

        seg.audio_path = wav_path
        seg.query_path = query_path
        seg.wav_samples = samples
        seg.wav_rate = rate
        seg.wav_channels = channels
        seg.wav_sampwidth = sampwidth
        seg.duration_frames = duration_frames

        print(
            f"  -> {wav_path} "
            f"({samples}/{rate}s, {duration_frames} frames)"
        )

    # 位置計算
    calc_timeline_positions(segments, fps)

    fcpxml_path = outdir / "timeline.fcpxml"
    manifest_path = outdir / "manifest.csv"
    edl_path = outdir / "timeline.edl"

    write_fcpxml(
        fcpxml_path=fcpxml_path,
        segments=segments,
        slides_dir=slides_dir,
        fps=fps,
        width=args.width,
        height=args.height,
        project_name=args.project_name,
        event_name=args.event_name,
        fcpxml_version=args.fcpxml_version,
    )
    write_manifest(manifest_path, segments, slides_dir, fps)

    if not args.no_edl:
        write_edl(edl_path, segments, slides_dir, fps)

    print("")
    print(f"[DONE] FCPXML:   {fcpxml_path}")
    if not args.no_edl:
        print(f"[DONE] EDL:      {edl_path}")
    print(f"[DONE] Manifest: {manifest_path}")
    print(f"[DONE] Audio:    {audio_dir}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n中断しました。", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        sys.exit(1)
