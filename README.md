<p align="center">
<img src="assets/CLEAN_logo.png" alt="CLEAN — Document Layer Studio" width="320" />
</p>

<h1 align="center">CLEAN Studio (v1)</h1>

<p align="center">
Turn noisy, scanned, or degraded documents into crisp, separated layers.<br/>
Powered by <strong>Google's Nano Banana</strong> with local <strong>OpenCV</strong> &amp; <strong>Pillow</strong> reconstruction.
</p>

<p align="center">
<img alt="Version" src="https://img.shields.io/badge/version-v1.0-111111?style=flat-square" />
<img alt="Python" src="https://img.shields.io/badge/python-3.10+-111111?style=flat-square" />
<img alt="Model" src="https://img.shields.io/badge/Nano%20Banana-Layer%20Decomposition-111111?style=flat-square" />
<img alt="Free Version" src="https://img.shields.io/badge/Free%20Edition-Coming%20Soon-555555?style=flat-square" />
</p>

---

## Demo

https://www.google.com/search?q=https://github.com/Kuldeep-Singh01/CLEAN/raw/main/assets/SAMPLE.mp4

> *If the video preview doesn't auto-play in your browser, [watch or download assets/SAMPLE.mp4](https://www.google.com/search?q=assets/SAMPLE.mp4).*

---

## Important — API Requirement

> **Paid API Required (v1):** The **Nano Banana** model is only available on a **paid Google AI Studio API plan**. The free API tier does **not** include access to Nano Banana.

### Free Open-Source Version (Coming Soon)
A completely **free version** of CLEAN is currently in development using the latest open-source image models:
- **Qwen 2.1 Image**
- **Ming Design 0.2**

---

## What It Outputs

From a single uploaded document scan, CLEAN produces **3 aligned layers**:

| Layer | Name | Description |
| :--- | :--- | :--- |
| **01** | **Text (RGBA)** | Transparent PNG containing only intentional content — text, signatures, stamps, seals, emblems, tables, borders, and photos. |
| **02** | **Noise & Background** | Isolated paper grain, speckles, stains, shadows, bleed-through, and scan lines reconstructed locally. |
| **03** | **White Background** | Clean, print-ready document with Layer 1 placed onto a solid white canvas. |

---

## System Design — Layer Decomposition Pipeline

CLEAN calls the generative model **only once** per image, then derives the remaining layers locally at zero extra API cost.

```mermaid
flowchart LR
    IN(["Input Scan\n(PNG / JPG / AVIF / WebP / TIFF)"]) --> PREP["Resize & Normalize\nCap longest side · RGB · JPEG"]
    PREP --> NB["Google Nano Banana\n(Single Paid API Call)"]

    NB --> L1(["Layer 1\nText · Transparent RGBA PNG"])

    L1 --> MASK["OpenCV Alpha Mask\nThreshold (α > 30) & 3×3 Dilate"]
    IN --> INP
    MASK --> INP["OpenCV Inpainting\n(INPAINT_TELEA)"]
    INP --> L2(["Layer 2\nNoise & Background PNG"])

    L1 --> COMP["Pillow Alpha Composite\nSolid White Canvas"]
    COMP --> L3(["Layer 3\nClean White-BG PNG"])
```

### How Each Step Works

1. **Prepare Input** — Resizes large scans cleanly to your configured max dimension (`2048px` default) to keep latency and token usage low.
2. **Extract Layer 1 (Nano Banana)** — Separates all intentional ink, stamps, seals, and artwork onto a transparent alpha channel while removing background noise and degradation.
3. **Build Layer 2 (Local OpenCV)** — Uses the alpha channel from Layer 1 as a stroke mask, dilates it slightly, and fills those stroke gaps with surrounding paper texture via `cv2.inpaint` (`INPAINT_TELEA`) to isolate the background/noise layer.
4. **Build Layer 3 (Local Pillow)** — Composites the transparent Layer 1 onto a pure white background for instant viewing, sharing, or printing.

---

## Quick Start

### 1. Clone the repository
```bash
git clone https://github.com/Kuldeep-Singh01/CLEAN.git
cd CLEAN
```

### 2. Install dependencies
```bash
pip install -r requirements.txt
```

### 3. Run the studio
```bash
python app.py
```

The studio opens automatically in your browser.

### 4. Add your Paid API Key
1. Click the **Settings** icon in the top-right corner.
2. Paste your **paid Google AI Studio API key** under **API & Pipeline**.
3. Pick your **Model ID**, **Image Size** (`1K` / `2K` / `4K`), **Outputs (N)**, and **System Prompt**.
4. Click **Save** — your settings stay saved for future runs.

---

## Requirements

```text
fastapi>=0.115.0
uvicorn[standard]>=0.30.0
python-multipart>=0.0.9
pydantic>=2.0.0
google-genai>=1.0.0
opencv-python>=4.10.0
numpy>=1.26.0
Pillow>=10.4.0
pillow-avif-plugin>=1.4.6
```

---

## Shortcuts

| Keys | Action |
| :--- | :--- |
| `Ctrl + Enter` / `Cmd + Enter` | Run layer decomposition |
| `←` / `→` | Switch between Layer 1, 2, and 3 |
| `Ctrl + V` | Paste an image from clipboard |
| `Esc` | Close Settings or History |

---

<p align="center">
Built by <strong>Kuldeep Singh</strong> · CLEAN v1
</p>
