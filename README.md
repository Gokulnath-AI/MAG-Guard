# MAG-Guard
### Self-Reconciling Memory-Augmented Agentic System

**MAG-Guard** is a closed-loop **Agentic Memory Firewall & Procedural Learner** built with **LangGraph**, **SQLite**, **deterministic write-time AUDN code gates**, an **isolated 5-second verifier sandbox**, and **Streamlit**.

> *"The model suggests; deterministic code decides."*

## Quick Start

1. **Activate the virtual environment:**
   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```
2. **Verify offline tests:**
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests/ -v
   ```
3. **Run the 20-scenario A/B benchmark:**
   ```powershell
   .\.venv\Scripts\python.exe -m evaluation.benchmark --mode live
   ```
4. **Launch the split-screen Streamlit live demo:**
   ```powershell
   .\.venv\Scripts\streamlit.exe run app.py
   ```

## Documentation

- Product Requirements: [mag_guard_product_requirements_document.md](mag_guard_product_requirements_document.md)
- Developer Blueprint: [mag_guard_developer_blueprint_setup_guide.md](mag_guard_developer_blueprint_setup_guide.md)
- Future Gateway Integration (Archived): [helperllm_integration/](helperllm_integration/)
