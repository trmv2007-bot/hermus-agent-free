# Rover Feature Overview

## What Rover Can Do

### Core Functions
- **Chat**: Type a question, get an answer with streaming response
- **Undo**: `rover undo` — reverses the last mutation (preview → journal → undo)
- **Understand**: `rover understand` — capability probe of what works on your machine

### Model Resolution (4 rungs, default order)
1. **Local model** — on machine, no key, no rate limit (Ollama/NoLlama)
2. **Keyless tier** — Pollinations, then OVHcloud AI Endpoints (free, no account)
3. **Free-tier key** — Groq, Mistral, OpenRouter, Gemini (no card required)
4. **Offline stub** — fails honestly if unreachable

### Permissions System
- **ALLOW/ASK/DENY** on every tool call
- Red-line policy: what the system will never do
- Full-access mode: `ROVER_FULL_ACCESS=1` bypasses approval gates
- Emergency stop: always live (Ctrl+C or `rover stop`)

### Computer Control
- Screen awareness (read-only picture)
- Permission-gated mouse/keyboard control
- Vision: UI tree parsing, app launching
- Desktop autonomy with explicit consent

### Memory & Learning
- Memory2 (typed + scored recall)
- Hybrid BM25 + dense vectors + RRF
- Decay lifecycle (half-life 30 days, archive purge)
- Cross-session persistence (skills, learnings)

### Voice
- TTS (OmniVoice + local prompts)
- STT (Whisper base/small)
- Hold-to-talk + audio playback
- Wake word + aliases

### Gateway & UI
- HTTP on `127.0.0.1:8000` + control room at `/control`
- SSE connections for real-time updates
- 3 essential tabs: Chat, Systems, Diagnostics
- Floating character + pointer UI

### Scheduler & Proactivity
- Background agent scheduling
- Quiet hours / proactive check-ins
- Checkpoint retention

### Safety
- CORS secure-by-default
- Sandbox modes (auto|docker|podman|gvisor|local|off)
- No paid service required/default
- Full access: `ROVER_FULL_ACCESS=1` for OS agent mode

---

## Key Numbers
- **1,627+ tests** — 1563 passed / 2 skipped / **0 failed**
- **30+ feature categories**
- **7 core settings** (consolidated from 23+ env vars)
- **8+ essential UI tabs** (streamlined from 8)