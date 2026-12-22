# AI Content Automation System — Python, RSVP video & workflow orchestration

> Turn researched scripts into short-form video through a modular Python pipeline. Explore the architecture, inspect historical example videos, and try a credential-free local demo.

**Developed by Adora Studios.** This repository is a technical portfolio and open-source prototype for AI-assisted video automation. It demonstrates research, cross-checking, deduplication, script generation, word-by-word video presentation, metadata, a PostgreSQL-backed workflow, and a Flask command center.

## See the result

[Watch the 60-second walkthrough](https://www.linkedin.com/feed/update/urn:li:ugcPost:7541072073926987776/) — architecture, the tested local MP4 output, and what the demo does (and does not) prove.

![Three frames captured from the tested offline RSVP demo, showing words displayed in sequence](https://res.cloudinary.com/fmkod982/image/upload/v1797931743/adora-ai-automation-rsvp-demo-preview-20261222.png)

## Try it in under a minute (no API key)

**Browser demo:** Download [demo/index.html](demo/index.html) (open the file in GitHub, then select Download raw file) and open it locally in a browser. Paste a short script, adjust reading speed, and press Play.

**Make an MP4 locally:** Clone or download the repository, install Python 3.11+ and FFmpeg (available on your PATH), then run:

```bash
python -m pip install Pillow
python demo/render_demo.py --output rsvp-demo.mp4
```

Customize the script:

```bash
python demo/render_demo.py --text "From script to video, one word at a time." --wpm 150 --output my-demo.mp4
```

The standalone demo is an isolated, rule-based recreation of the project's RSVP presentation technique; **it does not run the original AI-backed production renderer** and does not publish or send data anywhere. The sample MP4 was tested locally (720 × 1280, H.264 at 30 fps). The HTML's JavaScript was syntax-checked.

[Historical video outputs from the original pipeline](modules/module3/final_videos/) — this folder contains earlier generated videos. They are not new end-to-end test results.

## What the system demonstrates

| Problem | Approach |
|---|---|
| Repetitive content production | Research and AI script-generation stages |
| Unreliable generated facts | Additional provider checking and source verification |
| Duplicate topics | Similarity-based filtering and persistent records |
| Repetitive video editing | RSVP-inspired word frames, visual emphasis and FFmpeg assembly |
| Managing production state | PostgreSQL database and Flask dashboard |
| Manual execution | GitHub Actions workflow orchestration |

```mermaid
flowchart LR
    A[Research and topic filtering] --> B[Script and secondary checking]
    B --> C[RSVP video rendering]
    C --> D[Metadata]
    D --> E[Publishing integration]
    F[(PostgreSQL)] --- B
    F --- C
    F --- G[Flask command center]
```

**Project status:** The full pipeline is a legacy prototype and is not currently maintained end-to-end. The YouTube publishing integration is not operational. The new offline demonstration is usable without accounts or keys; this is not a claim that the production pipeline is repaired.

[Engineering case study: What I learned building the pipeline](docs/case-study.md)

## Work with Adora Studios

Interested in a custom automation workflow, a Python integration, content production tooling, or a technical collaboration? Contact [Adora Studios](mailto:adorastd@gmail.com) and describe the process you want to automate. Developers are also welcome to [open an issue](https://github.com/adorastd-coder/ai-content-automation-system/issues).

---

## Overview

This project explores the automation of short-form informational video production through independent software modules, AI services, external APIs, and automated workflows.

The system is designed to manage the content production process, from initial research and topic generation to script creation, video rendering, metadata preparation, and publishing.

Each stage is handled by a separate module, with a shared database coordinating information, processing states, and previously generated content.

I built the initial prototype after completing CS50x, then expanded it into a modular pipeline for script generation, verification, and video rendering.

The main objectives were to:

- Automate research and information gathering.
- Generate short-form informational scripts using AI.
- Introduce additional verification of AI-generated content.
- Reduce repetitive topic and script generation through similarity-based duplicate detection.
- Convert scripts into automatically rendered videos.
- Experiment with focused text presentation and contextual audio selection.
- Generate video metadata.
- Manage content production through a centralized database.
- Automate scheduled workflows and publishing.

The project combines AI orchestration, backend development, database management, media processing, and workflow automation into one modular system.

---

## Architecture

The application follows a modular pipeline architecture. Each module handles a specific stage of production, while the database maintains the state of the overall workflow.

```text
                   CONTENT PIPELINE
                         |
                         v
               MODULE 1: RESEARCH
                         |
                 Fact Generation
                 Source Checking
                 Filtering
                 Deduplication
                         |
                         v
                SCRIPT GENERATION
                         |
                 DeepSeek Generation
                 Groq Verification
                 Script Validation
                         |
                         v
                MODULE 3: VIDEO
                         |
                 Word Classification
                 RSVP Presentation
                 Category-Based Music
                 Frame Rendering
                 Video Assembly
                         |
                         v
               MODULE 4: METADATA
                         |
                 Title Generation
                 Descriptions
                 Tags and Hashtags
                 Metadata Validation
                         |
                         v
                 VIDEO PUBLISHING
                         |
                 YouTube API
                 Upload Handling
                 Scheduling
                 Duplicate Detection

                SHARED DATABASE
                PostgreSQL / Supabase

                MODULE 5
                COMMAND CENTER
                Dashboard
                Topic Management
                Pipeline Control
                Logs and Statistics

                AUTOMATION
                GitHub Actions
```

## Modules

### 1. Research and Script Generation

**Location:** `modules/module1/`

This module handles information gathering, fact generation, and the conversion of researched information into short-form video scripts.

#### Research and fact generation

- Gemini API integration with search grounding.
- DeepSeek fallback generation.
- Source URL verification.
- Fact filtering and validation.
- Niche distribution management.
- Similarity-based duplicate detection.
- Database conflict handling.

#### Script generation and verification

- DeepSeek-based script generation.
- Groq-based secondary checking and verification.
- Structured script generation.
- Fact accuracy verification.
- Script validation and length control.
- Duplicate similarity checks.

#### AI Cross-Verification

One of the design considerations in this project is reducing the risk of inaccuracies and hallucinations in AI-generated content.

The system uses a multi-provider approach in which DeepSeek is used for script generation and Groq is used as an additional checking stage.

The intention is to introduce another layer of scrutiny rather than relying entirely on the output of a single AI model.

This approach aims to:

- Identify potentially inaccurate generated statements.
- Introduce an additional verification stage.
- Improve the reliability of generated scripts.
- Reduce dependence on a single AI provider.
- Provide fallback options when a primary service is unavailable.

Cross-verification is a risk-reduction measure, not a guarantee that all generated information is factually correct.

#### Content Uniqueness and Duplicate Prevention

The system incorporates similarity-based duplicate detection to reduce repetitive content generation.

Rather than treating every generation request as completely new, it maintains records of previously processed topics and scripts.

Implemented mechanisms include:

- Similarity-based checks for potentially repeated content.
- Topic and script duplicate detection.
- Database conflict handling.
- Tracking previously processed content.
- Duplicate checks before content progresses through the pipeline.

The objective is to maintain content variety and avoid repeatedly generating the same or substantially similar material.

---

### 2. Video Generation Engine

**Location:** `modules/module3/`

The video generation engine converts generated scripts into rendered short-form videos.

Implemented functionality includes:

- AI-assisted word classification.
- Rule-based classification fallback.
- Dynamic text rendering using Pillow.
- Individual frame generation.
- Visual emphasis and animation effects.
- Category-based background music selection.
- FFmpeg-based video assembly.
- Video output management.

#### RSVP-Based Text Presentation

The system incorporates an RSVP-inspired approach: **Rapid Serial Visual Presentation**.

Instead of displaying information as conventional paragraphs or continuous lines, words are presented sequentially on screen.

This approach was selected as an experiment in creating a faster, more focused way of presenting short-form information.

The design aims to:

- Create a focused reading experience.
- Reduce the need for horizontal and vertical eye movement.
- Present information in a controlled sequence.
- Maintain a consistent visual rhythm.
- Keep attention directed toward the content being presented.

The objective is to make informational videos easier to follow without requiring viewers to read conventional blocks of text.

#### Category-Based Music Selection

The video engine uses category-based background music selection rather than relying on a single audio track for every video.

Music is selected according to the content category and its intended emotional atmosphere.

The design aims to:

- Match audio mood with the subject matter.
- Create an appropriate emotional atmosphere.
- Support viewer interest and curiosity.
- Complement the pacing and presentation of information.
- Avoid unnecessary distraction from the displayed content.

Music categories include:

- Uplifting
- Neutral
- Hype
- Dark

Together, sequential text presentation and contextual audio selection form the system's approach to short-form information delivery.

---

### 3. Metadata Generation and Publishing

**Location:** `modules/module4/`

This module handles video metadata preparation and publishing.

#### Metadata generation

- AI-assisted title generation.
- Video descriptions.
- Tags and hashtags.
- Fallback metadata generation.
- Metadata validation and local storage.

#### Publishing

- YouTube Data API v3 integration.
- OAuth 2.0 authentication.
- Video upload handling.
- Upload scheduling.
- SHA-256 file hashing.
- Duplicate upload detection.
- Upload history and database status tracking.

**Current limitation:** The YouTube publishing integration is not currently operational and requires further maintenance and verification.

---

### 4. Database Layer

**Location:** `db/db.py`

A centralized PostgreSQL database layer built using `psycopg2` and designed to manage content and processing states.

Responsibilities include:

- Database initialization.
- Schema creation and migrations.
- Topic management.
- Script and video records.
- Metadata storage.
- Upload records.
- Pipeline status tracking.
- Error logging.
- Processing statistics.

The pipeline uses a status-based workflow:

```text
new
 |
 v
scripted
 |
 v
video
 |
 v
meta
 |
 v
uploaded
```

Failed processing tasks are tracked separately.

The database also supports duplicate detection and helps maintain records of previously processed content.

---

### 5. Command Center

**Location:** `modules/module5/`

A Flask-based web dashboard developed to provide a centralized interface for managing the content pipeline.

Features include:

- Dashboard statistics.
- Topic management.
- Manual topic injection.
- Pipeline triggering through GitHub Actions.
- Processing status monitoring.
- Error log inspection.
- CSV data export.
- GitHub Actions execution monitoring.

---

### 6. Automation and Deployment

**Location:** `.github/workflows/`

GitHub Actions is used to automate pipeline execution.

The workflow includes:

- Scheduled execution.
- Manual workflow triggering.
- Python environment setup.
- Dependency installation.
- FFmpeg installation.
- Pipeline execution.
- Video artifact management.
- Final publishing stage.

The command center also includes Railway deployment configuration.

---

## Technology Stack

| Category | Technologies |
|---|---|
| Programming | Python |
| Database | PostgreSQL, Supabase |
| Backend | Flask |
| AI Integration | Google Gemini, DeepSeek, Groq |
| APIs | YouTube Data API v3 |
| Authentication | OAuth 2.0 |
| Image Processing | Pillow |
| Video Processing | FFmpeg |
| Automation | GitHub Actions |
| HTTP / API | Requests, OpenAI-compatible SDKs |
| Browser Automation | Playwright |

---

## Repository Structure

```text
ai-content-automation-system/
│
├── .github/
│   └── workflows/
│       ├── main.yml
│       └── pipeline.yml
│
├── db/
│   └── db.py
│
├── modules/
│   │
│   ├── module1/
│   │   ├── scraper.py
│   │   └── script.py
│   │
│   ├── module3/
│   │   ├── videng.py
│   │   ├── bug_music.py
│   │   ├── assets/
│   │   ├── music/
│   │   └── final_videos/
│   │
│   ├── module4/
│   │   ├── meta.py
│   │   ├── uploader.py
│   │   └── meta/
│   │
│   └── module5/
│       ├── command_center.py
│       ├── railway.toml
│       └── requirements.txt
│
└── README.md
```

---

## Contribute

Start with a small pull request. You do not need to run the whole pipeline to work on one module:

- [Document what each module needs to run locally](https://github.com/adorastd-coder/ai-content-automation-system/issues/2) (documentation).
- [Add a no-API demo for the RSVP video renderer](https://github.com/adorastd-coder/ai-content-automation-system/issues/1) (Python and FFmpeg).

Comment on the issue if you want to share your approach. In your pull request, note what you verified. The YouTube publishing integration is not currently operational; neither starter task requires it.

---

## Setup and Configuration

The project requires Python 3.11 and several external services.

### Prerequisites

- Python 3.11
- PostgreSQL database or Supabase PostgreSQL instance
- FFmpeg
- API credentials for the AI providers being used
- YouTube OAuth credentials for the publishing module

### Environment Configuration

The application reads configuration from environment variables and, in certain modules, a local `env/config.ini` configuration file.

Typical configuration variables include:

```env
DATABASE_URL=

OPENAI_API_KEY=
DEEPSEEK_API_KEY=
GEMINI_API_KEY=
HF_API_KEY=

ADMIN_PASSWORD=
FLASK_SECRET_KEY=

GITHUB_TOKEN=
GITHUB_REPO_OWNER=
GITHUB_REPO_NAME=

YOUTUBE_CLIENT_SECRET_B64=
YOUTUBE_TOKEN_PICKLE_B64=
```

Additional credentials may be required depending on the enabled modules and configured services.

**Important:** Never commit API keys, OAuth credentials, database connection strings, or authentication tokens to the repository.

### Database Initialization

The database schema and migration helpers are located in:

```text
db/db.py
```

Configure the database connection before initializing the schema.

### Running the Command Center

From the project root:

```bash
pip install flask psycopg2-binary requests
python modules/module5/command_center.py
```

For full pipeline execution, install the dependencies required by the individual modules and configure the relevant external services.

The GitHub Actions workflow provides the automated execution configuration.

**Note:** These instructions describe the project's configuration structure. Full end-to-end execution requires additional service credentials and operational maintenance.

---

## Engineering Concepts Explored

This project provided practical experience with:

- Modular software architecture.
- Python application development.
- Multi-provider AI integration.
- AI-generated content verification.
- Similarity-based duplicate detection.
- Database design and state management.
- Automated media processing.
- RSVP-based information presentation.
- Contextual audio selection.
- Third-party API integrations.
- Scheduled workflows.
- Authentication and external service integration.
- Error handling and logging.
- Workflow orchestration.
- Deployment configuration.

---

## Development History and Status

This project began as an early programming project after CS50x and evolved into a considerably larger system through subsequent redesigns and feature additions.

During development, I worked with multiple external APIs and services, encountered integration and database migration challenges, and experimented with different approaches to automated content production.

**Current status:** Legacy full-pipeline prototype / not actively maintained end-to-end. The standalone offline demo above is available for experimentation.

The project is retained as a record of the development process and as a resource for anyone interested in exploring its architecture or reusing its components.

Some integrations, particularly the YouTube publishing pipeline, require updates before the complete system can be used again.

---

## Usage, Attribution and License

**Copyright (c) 2026 Adora Studio.**

This project is shared under the **MIT License**. The new standalone demo is included under the same license.

You are welcome to explore, use, modify, and build upon individual modules or the complete system in your own projects.

Whether you want to reuse a particular component, experiment with the architecture, or adapt the entire pipeline, feel free to do so.

If you use or redistribute this project, please retain the original copyright and license notice.

I would also appreciate attribution to **Adora Studio**, along with a link to the original repository:

**Original Repository:**

https://github.com/adorastd-coder/ai-content-automation-system

The intention behind sharing this project is simple: make the work available so others can learn from it, experiment with it, and potentially develop something better.

If you build something interesting using it, feel free to share your work or contribute improvements back to the repository.

For the complete legal terms, see the [LICENSE](LICENSE) file.

---

**Developed by Adora Studio.**
