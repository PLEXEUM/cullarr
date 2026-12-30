# 🗑️ Cullarr

Cullarr is an automated movie management tool that intelligently scores and removes unwanted movies from your Radarr library. It integrates with Plex to track watch history and uses configurable scoring weights to determine which movies should be deleted first.

---

## ✨ Features

- **Smart Scoring Engine** - Movies scored based on age, size, quality, rating, and watch history
- **Plex Integration** - Tracks watched status and recency for smarter deletion decisions
- **Collection Support** - Delete entire TMDB collections together
- **Scheduled Automation** - Cron-based scoring and culling schedules
- **Web Dashboard** - Clean, responsive UI with poster grid view for easy management
- **Dry Run Mode** - Preview changes before making them
- **Plex Collection Sync** - Auto-tag scheduled movies to Plex collections
- **Plex OAuth** - Secure authentication without storing passwords
- **Deletion Staggering** - Spread deletions across multiple days
- **Log Management** - Configurable logging with in-app viewer
- **Deletion History** - Track successful and failed deletions
- **Keep Forever** - Permanently exclude any movie or collection from deletion

---

## 📋 Requirements

- **Radarr** (v3 or v4) – must have a working API key
- **Plex Media Server** (optional, but recommended) – for watch history
- **Python 3.10+** (if not using Docker)
- **Docker** (optional, but recommended)

---

## 🚀 Installation

### Using Docker (Recommended)

```bash
# Create a directory for config and logs
mkdir -p /path/to/cullarr-data

# Run the container
docker run -d \
  --name cullarr \
  -p 7447:7447 \
  -v /path/to/cullarr-data:/app/config \
  -v /path/to/cullarr-logs:/app/logs \
  -e LOG_LEVEL=INFO \
  -e LOG_MAX_SIZE_MB=10 \
  -e MAX_LOG_FILES=5 \
  plexeum/cullarr:latest
```

### Docker Compose

```yaml
version: '3.8'

services:
  cullarr:
    image: plexeum/cullarr:latest
    container_name: cullarr
    restart: unless-stopped
    ports:
      - "7447:7447"
    volumes:
      - ./cullarr-data:/app/config
      - ./cullarr-logs:/app/logs
    environment:
      - LOG_LEVEL=INFO
      - LOG_MAX_SIZE_MB=10
      - MAX_LOG_FILES=5
```

### Manual Installation

```bash
git clone https://github.com/PLEXEUM/cullarr.git
cd cullarr
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python -m app.main
```

Access the web interface at `http://localhost:7447`

---

## ⚙️ Configuration

### First Time Setup

1. **Radarr** – Enter your Radarr URL and API key, then click "Test & Save"
2. **Plex** – Add your Plex server URL, then click "Authenticate & Save" to complete OAuth login
3. **Collection** – Select an existing Plex collection where scheduled movies will be added
4. **Scoring Weights** – Adjust the 1-10 sliders to control deletion priorities
5. **Schedules** – Set cron expressions for auto-scoring and auto-culling
6. **Enable** – Toggle the main switch to activate automation

---

## Scoring Factors

| Factor | Slider Range | Default | Influence | Description |
|--------|--------------|---------|-----------|-------------|
| **Age** | 1-10 | 5 | 2-20% | Movies added longer ago score higher |
| **Size** | 1-10 | 5 | 2-20% | Larger files score higher |
| **Rating** | 1-10 | 5 | 2-20% | Lower TMDB ratings score higher |
| **Quality** | 1-10 | 5 | 2-20% | SD/DVD before 1080p before 4K |
| **Watched** | 1-10 | 5 | 2-20% | Unwatched movies score highest |
| **Score Base Floor** | User Setting | 10 (0-50) | Adds a minimum score to all movies. Higher values make more movies visible in the queue. Set to 0 for raw scores. |

### How It Works

Each slider independently controls its factor's influence. A slider at **10** gives that factor its maximum influence (20%), while a slider at **1** gives minimum influence (2%). Sliders do not affect each other — lowering one slider only reduces that factor's contribution, it does not automatically increase others.

### Total Influence

The sum of all sliders determines the overall scoring sensitivity. For example, all sliders at 5 gives 50% total influence (each slider at 5 = 10% influence × 5 sliders = 50%). This is intentional — you don't need to maximize every slider to get useful results. The scoring system works effectively at any total influence level, and scores are always displayed on a 0-100 scale for easy comparison.

### Score Base Floor

Cullarr adds a **minimum score** (base floor) to every movie to ensure even the safest movies are visible in the score queue. This helps you see the full spectrum of your library.

- **Default: 10** — gives every movie a minimum score of 10/100
- **Range: 0-50** — adjustable in Settings → Scoring Weights
- **Set to 0** to see raw, unfloored scores
- **Set higher** to make more movies appear in the score queue

Without a floor, the safest movies would cluster near 0, making it difficult to distinguish between them. The floor creates meaningful separation at the bottom of the queue.

**Note:** Movies marked **Keep** (see "Keeping a Movie" under Usage) have their score set to 0 on the next score run, so they display at the base floor. They never enter the scheduled queue regardless of the floor value or the minimum score threshold.

**Example:**
| Raw Score | Floor = 0 | Floor = 10 | Floor = 20 |
|-----------|-----------|------------|------------|
| 0.00      | 0         | 10         | 20         |
| 0.05      | 5         | 15         | 25         |
| 0.10      | 10        | 20         | 30         |
| 0.50      | 50        | 60         | 70         |
| 0.90      | 90        | 100        | 110*       |

*Scores are capped at 100 for display, but the underlying logic uses the full value.

### Understanding Your Scores

Scores are displayed on a 0-100 scale, with a **configurable base floor** (default 10) added to all movies. The floor ensures even the safest movies remain visible in the queue.

| Score Range | Priority | Description |
|-------------|----------|-------------|
| **90-100** | High | High priority for deletion — old, large, low-quality, unwatched movies |
| **70-89** | Moderate | Moderate priority — some factors make them candidates, others protect them |
| **50-69** | Lower | Lower priority — generally safe movies with some deletable traits |
| **10-49** | Very Safe | Very safe — recently added, high quality, watched, or highly rated |

*Note: If you set the floor to 0, raw scores below 10 will appear.*

---

### Cron Examples

| Expression | Description |
|------------|-------------|
| `0 3 * * 0` | Every Sunday at 3:00 AM |
| `0 2 * * *` | Every day at 2:00 AM |
| `*/30 * * * *` | Every 30 minutes |
| `0 4 1 * *` | First day of each month at 4:00 AM |

---

## 🎮 Usage

- **Queue Status** – Shows scheduled deletions and system health
- **Run Controls** – Manual scoring or culling with dry run mode
- **Scheduled Deletions** – View pending deletions and due dates
- **Score Queue** – Browse scored movies by deletion priority
- **Deletion History** – Review past deletions and failures

### Keeping a Movie

To permanently exclude a movie (or an entire collection) from deletion:

1. Click a poster to open its **details card**
2. Check the **Keep** box in the footer, next to the Close button
3. A 🔒 **Kept** badge appears on the card immediately

Checking **Keep** only sets the flag — nothing else changes right away. On the **next score run**, the movie's score drops to the score base floor, it is removed from the scheduled queue, and it is removed from the Plex "Movies Leaving Soon" collection. The movie file itself is never touched in Radarr or Plex.

Kept movies stay visible in the Score Queue (searchable by title) with the 🔒 Kept badge, so you can open the details card and uncheck **Keep** at any time to allow scoring again. Unchecking also resolves on the next score run.

For collections, the Keep box applies to the entire collection (all members).

### Dry Run Mode

### Dry Run Mode

Enable the **"Dry Run"** checkbox to preview results without making changes.

### Deletion Staggering

Set **"Deletions per day"** to spread deletions across multiple days.

### Protection Rules

- **Protection Days** – New movies have age score of zero
- **Plex Watch History** – Recently watched movies are protected
- **Collections** – Entire collections count as one queue slot
- **Keep Forever** – Checked movies are permanently excluded from deletion (score drops to base floor on next score run; never scheduled; cull runs skip them)

---

## 🔧 API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/radarr/config` | GET/POST/DELETE | Radarr configuration |
| `/api/plex/config` | GET/POST/DELETE | Plex configuration |
| `/api/plex/oauth/pin` | POST | Create Plex OAuth PIN |
| `/api/settings/weights` | GET/POST | Scoring weights |
| `/api/settings` | GET/POST | General settings |
| `/api/run/score` | POST | Trigger score run |
| `/api/run/cull` | POST | Trigger cull run |
| `/api/run/status` | GET | Get running status |
| `/api/dashboard/queue-status` | GET | Queue and health |
| `/api/dashboard/keep/{movie_id}` | POST | Set or clear keep-forever flag (`?keep=true\|false`) |
| `/api/logs` | GET/DELETE | Log management |

---

## 🛠️ Development

```bash
git clone https://github.com/PLEXEUM/cullarr.git
cd cullarr
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 7447
```

### Project Structure

```
cullarr/
├── app/
│   ├── api/              # FastAPI routers
│   ├── core/             # Business logic
│   ├── db/               # Database layer
│   ├── static/           # JS/CSS assets
│   ├── templates/        # Jinja2 templates
│   ├── utils/            # Helpers
│   └── main.py           # Entry point
└── requirements.txt
```

---

## 📝 Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `LOG_LEVEL` | `INFO` | DEBUG, INFO, WARNING, ERROR |
| `LOG_MAX_SIZE_MB` | `10` | Max log file size in MB |
| `MAX_LOG_FILES` | `5` | Number of rotated logs to keep |
| `RADARR_RETRY_ATTEMPTS` | `3` | Number of retry attempts for Radarr API calls |
| `RADARR_RETRY_DELAY_BASE` | `2` | Base delay in seconds (exponential backoff) |
| `RUN_TIMEOUT_SECONDS` | `7200` | Max runtime for score/cull jobs (seconds) |

---

## 🐛 Troubleshooting

**Radarr Connection Fails**
- Verify URL includes `http://` or `https://`
- Check API key is correct
- Ensure Radarr is accessible from Cullarr

**Plex Authentication Fails**
- Ensure Plex URL uses port `32400`
- Allow pop-ups for OAuth window
- Check Plex server allows connections

**No Movies in Score Queue**
- Run a manual score run first
- Verify Radarr has movies with files
- Check scoring weights aren't all minimum

---

## 📄 License

MIT License

---

**Cullarr** – Keep your library fresh, automatically. 🗑️