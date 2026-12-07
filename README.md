# C# TestGen Studio (.NET 8 & .NET 10+)

A modular, project-agnostic **Unit Test Generation** platform built specifically for **.NET 8** and **.NET 10+** C# solutions.

It pairs a syntax-aware C# AST pipeline (Roslyn + lexical regex fallback) with a self-healing **Dual-Agent Loop** (`AuthorAgent` + `CriticAgent` using xUnit, Moq, and FluentAssertions), accessible via both CLI and a Web UI Dashboard.

---

## Key Capabilities

- **.NET 8 & .NET 10+ Only**: Strictly validates and scaffolds projects targeting `net8.0` and `net10.0+` (rejecting unsupported TFMs such as `net9.0`, `net7.0`, and `net6.0`).
- **Custom AI Model Ready**: Configured via [`testgen/model_client.py`](testgen/model_client.py) (`CustomModelClient`) for internal or OpenAI-compatible `/v1/chat/completions` endpoints with Bearer auth and configurable SSL verification (`CUSTOM_MODEL_SSL_VERIFY=false`).
- **Dual-Mode C# AST Scanner**: Uses Roslyn (`Microsoft.CodeAnalysis.CSharp`) when available with an automatic lexical regex fallback (`testgen/csharp_lexer.py` + `testgen/scanner.py`).
- **Smart Context & Chunking**: Resolves transitive DTO/interface/enum/`DbContext` dependencies, skeletonizes contracts, ranks methods by branch complexity and uncovered lines, and respects token budgets.
- **Critic & TRX / Cobertura Evaluation**: Runs `dotnet test` with VSTest `.trx` failure traces and Coverlet Cobertura XML line coverage, rolling back regressions via `FileIterationMemory`.
- **Web UI Dashboard & CLI**: Dark-mode browser workspace (`http://127.0.0.1:5000`) with live log streaming, plus resumable batch CLI execution.

---

## Prerequisites

| Requirement | Verification | Notes |
|---|---|---|
| **.NET 8 or .NET 10+ SDK** | `dotnet --list-sdks` | Required for building, testing, and Roslyn scanning |
| **Python 3.10+** | `python --version` | Tested on Python 3.14 |

---

## Setup

```powershell
# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install Python dependencies
pip install -r requirements.txt

# 3. Copy environment template
copy .env.example .env

# 4. (Optional) Pre-build the Roslyn AST scanner
dotnet build tools/RoslynScanner/RoslynScanner.csproj -c Release

# 5. Verify environment
python verify_setup.py
```

---

## Custom AI Model Configuration (`.env`)

Configure your endpoint and credentials in `.env` (see [`.env.example`](.env.example)):

```env
CUSTOM_MODEL_BASE_URL=https://your-llm-host/v1/chat/completions
CUSTOM_MODEL_API_KEY=your_api_key_here
CUSTOM_MODEL_NAME=your_model_name
CUSTOM_MODEL_SSL_VERIFY=false
CUSTOM_MODEL_TIMEOUT=900
```

`AuthorAgent` (`testgen/author.py`) automatically loads these values via `CustomModelClient`.

---

## Quick Start

### Web UI Dashboard

```bash
python run_ui.py
```

Open `http://127.0.0.1:5000` to scan a solution, scaffold an xUnit test project, and run single-file or batch test generation.

### Command Line Interface

```bash
# 1. Scan a .NET 8 / .NET 10+ project or solution
python scan_project.py "C:\path\to\your\solution"

# 2. Scaffold xUnit test project(s)
#    (all source projects are referenced automatically from the scan manifest
#     and the nearest .sln; use --project to scaffold just one)
python scaffold_tests.py --project PaymentService

# 3. Verify reference wiring (read-only; add --fix to repair the test csproj)
python diagnose_references.py --project PaymentService

# 4. Generate tests for a single file
python generate_tests.py PaymentService.cs --manifest scan_output.json

# 5. Run batch test generation across all testable files
python batch_generate.py --all-projects --resume
```

---

## Repository Layout

```text
nemotron-csharp-testgen/
├── run_ui.py                 # Web UI launcher
├── ui_server.py              # HTTP backend & REST API
├── ui/                       # Frontend SPA (HTML, CSS, Vanilla JS)
├── scan_project.py           # CLI: Scan C# solution -> scan_output.json
├── scaffold_tests.py         # CLI: Scaffold xUnit test project(s)
├── generate_tests.py         # CLI: Single-file test generation
├── batch_generate.py         # CLI: Solution-wide batch orchestrator
├── verify_setup.py           # Environment & SDK verification
├── testgen/
│   ├── model_client.py       # Blank CustomModelClient stub (plug your model here)
│   ├── dotnet.py             # .NET 8 & .NET 10+ SDK/TFM detection & validation
│   ├── csharp_lexer.py       # Shared C# comment/string/brace/paren lexer
│   ├── scanner.py            # Roslyn + regex C# scanner & symbol table builder
│   ├── chunker.py            # Method chunking, prioritization, & skeletonization
│   ├── context.py            # Transitive dependency resolver & prompt builder
│   ├── author.py             # AuthorAgent & syntax-aware C# code extractor
│   ├── critic.py             # CriticAgent (dotnet test, TRX & Cobertura parser)
│   ├── memory.py             # Per-file iteration memory & regression rollback
│   ├── agent_loop.py         # Author <-> Critic orchestration loop
│   ├── scaffold.py           # xUnit + Moq + FluentAssertions project scaffolder
│   ├── state.py              # Thread-safe checkpoint tracker (.testgen_state.json)
│   └── logger.py             # Console, file, and audit trail logger
├── tools/RoslynScanner/      # .NET Roslyn AST scanner CLI
├── mock_project/             # Sample .NET 8 C# solution for testing
└── tests/                    # Automated Python test suite
```
