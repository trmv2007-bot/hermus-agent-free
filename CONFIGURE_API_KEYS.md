# Configure API Keys for Rover

## Quick Method: Edit .env File (Recommended)

1. Open `C:\Users\rishi\Agent\hermus-agent-free\.env` in any text editor
2. Add or modify API key lines:
   ```
   OPENAI_API_KEY=sk-2your-key
   GROQ_API_KEY=gsk-your-key
   GEMINI_API_KEY=AIza-your-key
   HF_TOKEN=hf-your-key
   ANTHROPIC_API_KEY=sk-ant-your-key
   ```
3. Save the file
4. Restart Rover: `.\rover`

## Control Room Method

1. Open `http://127.0.0.1:8000/control` in your browser
2. Navigate to **Settings** → **API Keys** section
3. Enter the key name and value
4. Click **Save**
5. Rover will auto-detect the new key

## CLI Method

```powershell
# Set a key temporarily (doesn't persist)
$env:OPENAI_API_KEY="sk-2your-key"

# Or via rover command:
rover config set OPENAI_API_KEY=sk-2your-key
```

## Available API Keys

| Key | Purpose | Example |
|-----|---------|---------|
| `OPENAI_API_KEY` | OpenAI models (GPT-4o, GPT-4) | `sk-2...` |
| `GROQ_API_KEY` | Groq fast inference | `gsk-2...` |
| `GEMINI_API_KEY` | Google Gemini | `AIza2...` |
| `HF_TOKEN` | HuggingFace models | `hf-2...` |
| `ANTHROPIC_API_KEY` | Claude models | `sk-ant-2...` |

## How It Works

Rover auto-discovers keys from 3 sources (in priority order):
1. **`.env` file** — persistent, recommended
2. **Environment variables** — temporary, per-session
3. **Control room UI** — manual override

When Rover starts, it reads keys in order: `.env` first, then env vars, then control room settings.

## Need Help?

- Ensure your key has `sk-` prefix for OpenAI/Groq
- Get keys from: platform.openai.com, platform.groq.com, makersuite.google.com, huggingface.co
- Restart Rover after adding new keys