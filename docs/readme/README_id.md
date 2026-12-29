<div align="center">

[English](../../README.md) · Bahasa Indonesia

<br />

<img src="../assets/prometheus-logo.jpg" alt="Logo Upgrade Risk Analyst" width="160" />

# Upgrade Risk Analyst

**FORE: Find Out Risks Early**

Lihat apa yang berisiko rusak sebelum meng-upgrade paket Python — lengkap dengan sitasi.

Periksa perubahan yang mematahkan kompatibilitas (*breaking changes*) antara dua versi pustaka Python, petakan langsung ke baris kode `file:line` di proyek lokal Anda, dan tinjau tautan sumber resminya — tanpa memasang paket tersebut, tanpa Docker, dan tanpa mengirim kode Anda ke LLM.

[![CI](https://github.com/KapalaBintang/FORE/actions/workflows/ci.yml/badge.svg)](https://github.com/KapalaBintang/FORE/actions/workflows/ci.yml)
[![Lisensi: MIT](https://img.shields.io/badge/license-MIT-E8651A?style=flat-square)](../../LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-111111?style=flat-square)](../../pyproject.toml)

<br />

<img src="../assets/hero-scan.png" alt="Keluaran terminal nyata dari repo-analyst scan examples/sample-httpx-app --to httpx==0.28.0 yang menandai client.py:5 dengan empat tautan sumber GitHub" width="1000" />

<sub>Keluaran nyata tanpa suntingan dari <code>repo-analyst scan</code> pada <a href="../../examples/sample-httpx-app">examples/sample-httpx-app</a>, dirender dengan <a href="../../scripts/render_readme_hero.py">scripts/render_readme_hero.py</a>.</sub>

</div>

---

## Apa yang dilakukan alat ini

Upgrade Risk Analyst membandingkan dua versi paket Python menggunakan metadata PyPI dan diff AST Python statis antar-tag GitHub, tanpa memasang atau menjalankan paket tersebut. Alat ini memindai kode lokal Anda dengan modul `ast` bawaan Python untuk menunjukkan baris `file:line` yang terdampak penghapusan parameter, fungsi, atau kelas — sambil menjaga kode sumber Anda tetap berada di mesin lokal. Jika butuh konteks lebih dalam, mode penuh opsional (CLI, antarmuka web, atau server MCP *read-only* dengan 11 alat) juga membaca changelog, rilis, PR yang digabung, dan *issue* pasca-rilis lalu memverifikasi setiap sitasi terhadap sumbernya. Saat cakupan tidak lengkap atau hanya sinyal deterministik yang dijalankan, peringatan ditampilkan di bagian atas dan alat ini tidak pernah menyatakan upgrade aman (`low`).

---

## Mulai cepat

CLI ringan **tidak memerlukan Docker, Postgres, ataupun kunci LLM** (`23` paket runtime, tanpa `torch`). Diverifikasi langsung dari GitHub pada virtual environment Python 3.12 bersih:

```bash
pip install git+https://github.com/KapalaBintang/FORE.git
repo-analyst quickcheck httpx 0.27.0 0.28.0
repo-analyst scan ./proyek-anda --to httpx==0.28.0
```

Tetapkan `GITHUB_TOKEN` (opsional) untuk menaikkan batas anonim GitHub sebesar 60 permintaan/jam.

> **Status pemasangan:** `pip install git+https://github.com/KapalaBintang/FORE.git` telah diverifikasi pada virtual environment Python 3.12 bersih (`repo-analyst 0.13.0`, tanpa `torch`). PyPI (`pip install repo-analyst` / `uvx repo-analyst`) **belum dipublikasikan**. Untuk pemasangan penuh (agen, indeks Postgres, web UI, atau server MCP), lihat [`docs/reference.md`](../reference.md#full-setup-agent-postgres-web-ui-mcp).

---

## GitHub Action

> **Status: terverifikasi pada pull request nyata dalam repositori yang sama** ([bintang25272552-web/fore-test#1](https://github.com/bintang25272552-web/fore-test/pull/1): komentar terpasang, `client.py:3` ditandai untuk `proxies`, pemeriksaan lulus, cakupan penuh). Pembaruan komentar pada *push* kedua dan PR dari fork (*fallback* ke Job Summary saja) **masih belum diuji pada PR nyata** (baru diuji secara offline); lihat [langkah pengujian](../reference.md#testing-the-github-action-on-a-throwaway-repo).

Tambahkan `.github/workflows/upgrade-risk.yml` untuk menjalankan pemeriksaan deterministik dan menuliskan satu komentar PR yang diperbarui otomatis setiap kali pin di `requirements*.txt` atau `pyproject.toml` berubah (tanpa LLM atau secret tambahan):

```yaml
name: Upgrade Risk Check

on:
  pull_request:
    paths:
      - "**/requirements*.txt"
      - "**/pyproject.toml"

permissions:
  contents: read
  pull-requests: write

jobs:
  upgrade-risk:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0

      # Berfungsi setelah tag v0.13.0 didorong (atau gunakan SHA commit yang sudah didorong)
      - uses: KapalaBintang/FORE@v0.13.0
        with:
          max-packages: "5"
```

---

## Contoh

Kedua contoh di bawah ini merupakan hasil eksekusi nyata tanpa panggilan LLM (Contoh 1 dijalankan dengan `GITHUB_TOKEN` untuk cakupan AST GitHub penuh; Contoh 2 dijalankan secara anonim tanpa token).

### 1. Memindai proyek lokal sebelum upgrade `httpx` (`0.27.0` -> `0.28.0`)

```bash
repo-analyst scan examples/sample-httpx-app --to httpx==0.28.0
```

- **Hasil:** `Verdict: HIGH (signals-only)` — menandai `client.py:5 [httpx.Client.__init__] call passes affected keyword argument 'proxies'` (`Affected code lines (1)`, `7` temuan lain dipisah pada `No usage found`; cakupan AST penuh dalam `40` permintaan — `2` PyPI, `38` GitHub — selama `36.23` detik).
- **Sumber rujukan:** [`httpx/_client.py#L1363` (0.27.0)](https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py#L1363) -> [`httpx/_client.py#L1355` (0.28.0)](https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L1355), dan [`httpx/_client.py#L618` (0.27.0)](https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py#L618) -> [`httpx/_client.py#L641` (0.28.0)](https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L641).

### 2. Pemeriksaan cepat paket (`iniconfig` `1.1.1` -> `2.0.0`)

```bash
repo-analyst quickcheck iniconfig 1.1.1 2.0.0
```

- **Hasil:** `Verdict: HIGH (signals-only)` — 2 temuan deterministik dengan cakupan AST GitHub penuh (9 permintaan, 4 berkas dianalisis, 7.49 detik):
  - `[HIGH]` Penghapusan fungsi publik `setup.main`.
  - `[MEDIUM]` Nilai bawaan parameter `convert` pada `iniconfig.IniConfig.get` berubah dari `str` menjadi `None`.
- **Sumber rujukan:** [`src/iniconfig/__init__.py` (v1.1.1)](https://github.com/pytest-dev/iniconfig/blob/v1.1.1/src/iniconfig/__init__.py), [`src/iniconfig/__init__.py` (v2.0.0)](https://github.com/pytest-dev/iniconfig/blob/v2.0.0/src/iniconfig/__init__.py), dan [perbandingan `v1.1.1...v2.0.0`](https://github.com/pytest-dev/iniconfig/compare/v1.1.1...v2.0.0).

---

## Antarmuka Web

Lebih suka memakai browser daripada CLI? Frontend React + TypeScript (`web/`) menyediakan galeri 16 paket tanpa API key, progres SSE langsung dengan kunci BYOK hanya di memori, serta pemeriksaan dampak opsional. Kode yang ditempel untuk pemeriksaan dampak di Antarmuka Web **dikirim ke server API** (`POST /v1/reports`) untuk pemindaian AST Python di memori — **tidak pernah dikirim ke LLM** dan **kode sumber mentah tidak pernah disimpan** (hanya lokasi kecocokan `file:line` yang disertakan bila Anda memilih `store_impact`; menjalankan sendiri lewat `repo-analyst serve` menjaga server tetap di `127.0.0.1`, dan CLI `repo-analyst scan` tidak pernah mengirim kode keluar dari mesin Anda).

<div align="center">

<img src="../assets/web-showcase.gif" alt="Tampilan animasi antarmuka web Upgrade Risk Analyst dengan obor Prometheus beranimasi GSAP, kartu AST signal diff, dan coverage gate bertema gelap" width="780" />

<sub>Direkam langsung dari <code>web/dist</code> menggunakan <a href="../../scripts/render_web_showcase.py">scripts/render_web_showcase.py</a>. Jalankan secara lokal lewat <a href="../reference.md#full-setup-agent-postgres-web-ui-mcp"><code>repo-analyst serve</code></a> atau Docker.</sub>

</div>

---

## Cara kerja

CLI bawaan (`quickcheck`, `scan`) dan GitHub Action hanya menjalankan pemeriksaan deterministik: mengambil metadata rilis PyPI dan berkas `.py` yang berubah antar-tag GitHub, membandingkan tanda tangan AST publik, lalu mencocokkan simbol terdampak dengan repositori lokal Anda tanpa mengunggah kode Anda. Mode penuh opsional menambahkan indeks hibrida Postgres + pgvector, server MCP *read-only* dengan 11 alat, dan agen LangGraph yang membaca changelog, PR yang digabung, serta *issue* pasca-rilis lalu memeriksa setiap klaim terhadap sitasinya.

```mermaid
flowchart LR
    REQ["Paket + FROM..TO"] --> SIG["Sinyal Deterministik (PyPI + AST statis)"]
    SIG --> SCAN["Pemindaian AST Lokal (kode tetap lokal)"]
    SCAN --> OUT["Laporan Risiko Bersitasi (CLI, Markdown, JSON, PR)"]
    REQ -. "mode penuh opsional" .-> FULL["11 Alat MCP + Agen LangGraph (Changelog, PR, Issue)"]
    FULL -. "sitasi terverifikasi" .-> OUT
```

---

## Hasil evaluasi

Kami menguji apakah membaca PR, *issue*, dan diff AST mengungguli pendekatan changelog saja untuk perubahan yang tidak tercatat di changelog. **Hipotesis tersebut tidak didukung pada kedua *split*:**
- **Dev (`n=6`):** `agent` dan `agent+signals` meningkatkan *recall* keseluruhan (`0.5533` vs `0.3867`), tetapi imbang pada *hidden recall* (`0.3000` vs `0.3000`) dengan presisi lebih rendah (`0.2236` vs `0.2923`) dan kecocokan vonis lebih rendah (`4/6` vs `5/6`).
- **Test (`n=4`):** `baseline-a` mengungguli `agent` dan `agent+signals` pada *recall* keseluruhan (`0.8750` vs `0.6250`), *hidden recall* (`0.7500` vs `0.5000`), presisi (`0.2649` vs `0.1906`), dan kecocokan vonis (`3/4` vs `2/4`), sementara `agent` dan `agent+signals` mencatat akurasi sitasi (`1.0000` / `0.9333` vs `0.7500`) dan *groundedness* (`1.0000` / `0.8833` vs `0.7500`) lebih tinggi dengan ~6.5–6.75× jumlah permintaan LLM.

### Dev split (`evals/datasets/cases.jsonl`, `n=6`, `nvidia/nemotron-3.5-super-vl:free`)

| Mode | Recall | Presisi | Hidden recall | Akurasi sitasi | Groundedness | Unjudged | Kecocokan vonis | Permintaan / laporan |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline-a` (changelog saja) | 0.3867 | 0.2923 | 0.3000 | 1.0000 | 1.0000 | 0* | 0.8333 (5/6) | 1.00 |
| `baseline-b` (RAG satu tahap) | 0.3067 | 0.2177 | 0.1000 | 0.9000 | 0.9000 | 0 | 0.5000 (3/6) | 1.00 |
| `agent` (LangGraph tanpa sinyal) | 0.5533 | 0.2317 | 0.3000 | 1.0000 | 1.0000 | 0 | 0.6667 (4/6) | 6.67 |
| `agent+signals` (LangGraph + sinyal AST/PyPI) | 0.5533 | 0.2236 | 0.3000 | 0.9821 | 0.9527 | 0* | 0.6667 (4/6) | 6.50 |
| `skill` (bundel MCP + `SKILL.md`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |

### Test split (`evals/datasets/cases.jsonl`, `n=4`, `nvidia/nemotron-3.5-super-vl:free`)

| Mode | Recall | Presisi | Hidden recall | Akurasi sitasi | Groundedness | Unjudged | Kecocokan vonis | Permintaan / laporan |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline-a` (changelog saja) | 0.8750 | 0.2649 | 0.7500 | 0.7500 | 0.7500 | 0 | 0.7500 (3/4) | 1.00 |
| `baseline-b` (RAG satu tahap) | 0.3333 | 0.3000 | 0.0000 | 0.6500 | 0.6500 | 0 | 0.2500 (1/4) | 1.00 |
| `agent` (LangGraph tanpa sinyal) | 0.6250 | 0.1938 | 0.5000 | 1.0000 | 1.0000 | 0 | 0.5000 (2/4) | 6.50 |
| `agent+signals` (LangGraph + sinyal AST/PyPI) | 0.6250 | 0.1906 | 0.5000 | 0.9333 | 0.8833 | 0 | 0.5000 (2/4) | 6.75 |
| `skill` (bundel MCP + `SKILL.md`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |

**Catatan metodologis & bagian yang belum diverifikasi** (daftar berkas JSON sumber dan rincian di [`docs/launch.md`](../launch.md) dan [`docs/decisions.md`](../decisions.md)):
- **Ukuran sampel:** `n=6` pada `dev`, `n=4` pada `test` (total `10` kasus); `control_pass_count` bernilai `0/1` di semua mode pada kedua *split*.
- **Kasus uji (*test split*) sempat dilihat sebelum dua perbaikan** (resolusi pewarisan/re-ekspor AST dan *batching* hakim sitasi), sehingga hasil *test split* tidak sepenuhnya *blind*.
- **Label acuan (*gold labels*) ditulis sendiri** oleh pembuat proyek.
- **Mode `skill` belum diukur** (`TBD`; baru diuji secara offline dengan LLM tiruan).
- **Instalasi klien MCP belum diverifikasi** secara langsung pada klien eksternal (konfigurasi di [`docs/install.md`](../install.md)).
- **Pelacakan Langfuse hanya mencakup perintah CLI `check`**, bukan `eval` atau API web FastAPI.
- **GitHub Action telah diverifikasi pada PR nyata dalam repositori yang sama** ([bintang25272552-web/fore-test#1](https://github.com/bintang25272552-web/fore-test/pull/1)); pembaruan komentar pada *push* kedua dan PR dari fork masih belum diuji secara langsung (baru diuji secara offline).
- *\*`baseline-a` dan `agent+signals` pada `dev` dicatat sebelum kolom `total_unjudged_citations` ditambahkan; seluruh batch penilaian selesai dengan 0 temuan `unjudged`.*

---

## Batasan

- **Mode `signals-only` tidak membaca teks prosa:** `quickcheck`, `scan`, dan GitHub Action tidak membaca changelog, PR, atau *issue*, sehingga tidak mendeteksi perubahan perilaku tanpa perubahan tanda tangan dan tidak pernah mengeluarkan vonis `low`.
- **AST statis tidak menangkap pola Python dinamis:** penghapusan berbasis `__getattr__` modul (misalnya `flask.escape` dan `flask.Markup` pada Flask 2.3.3 -> 3.0.0), *monkey-patching* saat runtime, impor dinamis, serta penggunaan `getattr`/`eval`/`exec` tidak terdeteksi.
- **Hanya pin eksak:** `scan` dan Action hanya membaca `requirements*.txt` dan `pyproject.toml` dengan pin `==`; berkas kunci (*lock file*) seperti `uv.lock`, `poetry.lock`, atau `Pipfile.lock` tidak diparsing.
- **Batas permintaan GitHub anonim:** tanpa `GITHUB_TOKEN`, batas 60 permintaan/jam GitHub menyebabkan cakupan AST parsial (ditandai pada peringatan di bagian atas keluaran).
- **Cakupan uji langsung GitHub Action:** sudah diverifikasi pada PR nyata dalam repositori yang sama; pembaruan komentar pada *push* kedua dan PR dari fork masih belum diuji secara langsung.

---

## Dokumentasi

- [Panduan Referensi & Pemasangan Lengkap](../reference.md) — pemasangan agen/Postgres/web penuh, 11 alat MCP, daftar teknologi, struktur proyek, gerbang CI, penanganan kegagalan, panduan uji Action, dan peta jalan
- [Panduan Instalasi](../install.md) — CLI lokal, Docker self-host, klien MCP, dan `skills/upgrade-risk/SKILL.md`
- [Referensi Alat MCP](../mcp-tools.md) — skema dan batasan untuk seluruh 11 alat MCP *read-only*
- [Graf Agen](../agent-graph.md) — diagram alur LangGraph terkompilasi
- [Spesifikasi API Publik & BYOK](../api.md) — endpoint FastAPI, streaming SSE, galeri, dan aturan penanganan kunci
- [Observabilitas](../observability.md) — pelacakan Langfuse self-host opsional, redaksi rahasia, dan pelacakan biaya
- [Memori & Privasi](../memory.md) — TTL cache repositori dan jaminan privasi kode lokal
- [Keputusan Desain](../decisions.md) — catatan keputusan arsitektur dan evaluasi
- [Perbandingan Mode & Demo](../launch.md) — perbandingan tiga mode dan panduan demo
- [Panduan Kontribusi](../../CONTRIBUTING.md) — persiapan lokal, perintah pengujian, aturan keamanan, dan daftar periksa PR

---

## Lisensi

MIT — lihat [LICENSE](../../LICENSE).
