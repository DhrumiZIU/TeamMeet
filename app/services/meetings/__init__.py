"""
app/services/meetings — Phase 4 "Voice AI and meetings".

  settings_store   admin-selected ASR model / custom vocabulary / LLM flag (DB `settings` table)
  ollama_client    optional loopback-only Ollama with strict JSON validation (OFF by default)
  proposals        meeting transcript → review proposals (owner, due date, priority, confidence, duplicates)
  minutes          Decisions / Action Items / Blockers / Risks (rule-based; optional LLM polish)
  pipeline         persist a meeting (segments + proposals + minutes + search text)
  access           meeting visibility / write scope (scope.py rules applied to meetings)
  review           accept / reject / edit / merge → Tasks via the existing task fields
  export           print-safe PDF (pdf_export) + Excel (export_palette)
  quality          enrollment quality coach metrics + plain-language tips (no audio persisted)
  voice_lab        calibration wizard orchestration (subprocess runner) + drift dashboard
"""
