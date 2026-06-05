# VOICEVOX Slide FCPXML Tool v3

TSV形式の台本をVOICEVOXでWAV化し、スライド画像と音声を配置したFCPXMLを出力するツールです。
補助としてEDLとmanifest.csvも出力します。

## 準備

```bash
pip install requests
```

VOICEVOX EditorまたはVOICEVOX Engineを起動し、通常の `http://127.0.0.1:50021` でアクセスできる状態にします。

## フォルダ例

```text
project/
  voicevox_slides_fcpxml_v3.py
  script.tsv
  slides/
    slide_001.png
    slide_002.png
    slide_003.png
```

## 実行例

```bash
python voicevox_slides_fcpxml_v3.py --script script.tsv --slides slides --outdir build --fps 30 --default-speaker 3
```

29.97fpsの場合:

```bash
python voicevox_slides_fcpxml_v3.py --script script.tsv --slides slides --outdir build --fps 29.97 --default-speaker 3
```

## 出力

```text
build/
  timeline.fcpxml
  timeline.edl
  manifest.csv
  audio/
  queries/
```

## FCPXML構造

primary storylineには全体尺のgapを1本置きます。
そのgapに対して、スライド画像を lane=1、VOICEVOX音声を lane=-1 のconnected clipとして配置します。

## TSV列

必須列:

- slide
- text

任意列:

- order
- speaker
- image
- pause_before
- pause_after
- speedScale
- pitchScale
- intonationScale
- volumeScale
- prePhonemeLength
- postPhonemeLength
- outputSamplingRate
- outputStereo
- enableInterrogativeUpspeak

同じ `slide` の行は同じスライド上に配置され、`order` 順に音声が並びます。
