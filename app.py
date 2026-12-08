"""CareerMatch AI - Gradio application entry point (Render-ready).

Run locally:  python app.py   ->  http://localhost:7860
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")  # no analytics/telemetry (privacy)

import gradio as gr
from fastapi import FastAPI

from config import Settings, load_settings
from core.analysis_engine import TASK_BOTH, TASK_LETTER, AnalysisBundle, AnalysisEngine, MissingJobTitle
from core.output_validator import InvalidAIResponse
from exporters import docx_generator
from generators import keyword_generator as kg
from generators.cover_letter_generator import build_letter_text
from providers.base_provider import LLMProvider, ProviderError
from providers.mock_provider import MOCK_MODEL_ID, MockProvider
from providers.model_registry import AUTO_VALUE, ModelRegistry
from providers.openrouter_provider import OpenRouterProvider
from security import input_validation as iv
from security.privacy import ACK_LABEL, PRIVACY_NOTICE, TempFileManager
from security.rate_limiter import RateLimitExceeded, RateLimiter

log = logging.getLogger("careermatch.app")
MOCK_VALUE = "__mock__"
TAGLINE = "Your experience. Their requirements. A better application."

CSS = """
.gradio-container {max-width: 1120px !important; margin: auto; background:#f8fafc;}
.cm-hero h1 {color:#0f1f3d; font-size:2.1rem; margin:0 0 .2rem 0; letter-spacing:-.02em;}
.cm-hero p {color:#475569; margin:0; font-size:1.05rem;}
.cm-card {background:#fff; border:1px solid #e2e8f0; border-radius:16px; padding:18px 20px; margin:10px 0;}
.cm-card h2 {color:#0f1f3d; font-size:1.05rem; margin:0 0 4px 0;}
#analyze-btn {font-size:1.05rem; font-weight:700; letter-spacing:.04em; border-radius:12px;}
.cm-msg {border-radius:12px; padding:12px 16px; margin:8px 0; font-size:.95rem;}
.cm-ok {background:#ecfdf5; border:1px solid #a7f3d0; color:#065f46;}
.cm-err {background:#fef2f2; border:1px solid #fecaca; color:#991b1b;}
.cm-warn {background:#fffbeb; border:1px solid #fde68a; color:#92400e; border-radius:12px; padding:10px 14px; margin:8px 0;}
.cm-info {background:#eff6ff; border:1px solid #bfdbfe; color:#1e3a8a;}
.cm-score {background:#fff; border:1px solid #dbeafe; border-left:5px solid #2563eb; border-radius:12px; padding:12px 16px; margin-bottom:10px; color:#0f1f3d;}
.cm-score span {display:block; color:#64748b; font-size:.85rem; margin-top:2px;}
.cm-sec {background:#fff; border:1px solid #e2e8f0; border-radius:14px; padding:12px 16px; margin:12px 0;}
.cm-sec h3 {color:#0f1f3d; margin:0 0 6px 0; font-size:1.02rem;} .cm-sec h3 small {color:#64748b; font-weight:500; margin-left:6px;}
.cm-matched_high {border-left:5px solid #16a34a;} .cm-matched_other {border-left:5px solid #86efac;}
.cm-underrepresented {border-left:5px solid #f59e0b;} .cm-recommended_keyword {border-left:5px solid #2563eb;}
.cm-gap {border-left:5px solid #dc2626;} .cm-improvement {border-left:5px solid #64748b;}
.cm-note {color:#92400e; font-size:.85rem; margin:0 0 6px 0;} .cm-empty {color:#94a3b8; font-size:.9rem; margin:0;}
.cm-item {border-top:1px solid #f1f5f9; padding:8px 0; color:#1e293b;} .cm-head {display:flex; gap:8px; align-items:center;}
.cm-row {font-size:.9rem; color:#334155; margin-top:3px;} .cm-row span {color:#64748b; font-weight:600; margin-right:6px;}
.cm-badge {font-size:.72rem; padding:2px 8px; border-radius:999px; font-weight:600;}
.cm-high {background:#dcfce7; color:#166534;} .cm-med {background:#fef3c7; color:#92400e;} .cm-low {background:#e2e8f0; color:#475569;}
@media (max-width: 640px) {.cm-hero h1 {font-size:1.6rem;} .gradio-container {padding:6px !important;}}
"""


def _esc(t: str) -> str:
    import html
    return html.escape(t)


def _m(kind: str, text: str) -> str:
    return f'<div class="cm-msg cm-{kind}">{_esc(text)}</div>'


# ------------------------------------------------------------------------------ wiring
class AppContext:
    def __init__(self, settings: Settings, provider: LLMProvider | None = None):
        self.s = settings
        self.provider = provider or build_provider(settings)
        self.registry = ModelRegistry(self.provider, settings)
        self.mock = self.provider if isinstance(self.provider, MockProvider) else (
            MockProvider() if settings.enable_mock_in_ui else None)
        self.engine = AnalysisEngine(settings, self.provider)
        self.mock_engine = AnalysisEngine(settings, self.mock) if self.mock else None
        self.limiter = RateLimiter(settings.rate_limit_per_client, settings.rate_limit_window_seconds,
                                   settings.global_rate_limit_per_hour, settings.max_concurrent_analyses)
        self.files = TempFileManager(settings.temp_file_ttl_seconds)

    def pick(self, selection: str | None) -> tuple[AnalysisEngine, str, str, bool]:
        """Return (engine, model_id, label, is_mock)."""
        if selection == MOCK_VALUE and self.mock_engine:
            return self.mock_engine, MOCK_MODEL_ID, "Mock model via Mock provider", True
        model = self.registry.resolve(selection)
        is_mock = isinstance(self.provider, MockProvider)
        return self.engine, model, self.registry.describe(selection), is_mock

    def choices(self) -> list[tuple[str, str]]:
        ch = self.registry.choices()
        if self.mock and not isinstance(self.provider, MockProvider):
            ch.append(("Mock provider (offline demo, not AI)", MOCK_VALUE))
        return ch


def build_provider(s: Settings) -> LLMProvider:
    choice = s.llm_provider
    if choice == "mock" or (choice == "auto" and not s.has_api_key):
        return MockProvider()
    return OpenRouterProvider(s)


def _client_id(request: gr.Request | None) -> str:
    if request is None:
        return "local"
    fwd = request.headers.get("x-forwarded-for", "") if request.headers else ""
    return (fwd.split(",")[0].strip() or (request.client.host if request.client else "unknown"))


# ------------------------------------------------------------------------------ UI
def build_ui(ctx: AppContext) -> gr.Blocks:
    s = ctx.s
    status = ctx.provider.get_provider_status()
    theme = gr.themes.Base(primary_hue="blue", neutral_hue="slate", radius_size="lg",
                           font=["system-ui", "Segoe UI", "Arial", "sans-serif"])
    with gr.Blocks(title="CareerMatch AI", theme=theme, css=CSS, analytics_enabled=False) as demo:
        bundle_state, report_state = gr.State(None), gr.State(None)
        gr.HTML(f'<div class="cm-hero"><h1>CareerMatch AI</h1><p>{TAGLINE}</p></div>')
        if status.mode == "mock":
            gr.HTML(_m("info", "Mock mode is active: no AI key is configured, so results come from simple offline rules. "
                       "Set OPENROUTER_API_KEY for real AI output."))
        elif not status.available:
            gr.HTML(_m("err", f"AI model service unavailable: {status.message}"))

        with gr.Group(elem_classes="cm-card"):
            gr.Markdown("## 1 · Job advertisement")
            job_mode = gr.Radio(["Paste Job Description", "Job Advertisement URL"], value="Paste Job Description", show_label=False)
            job_text = gr.Textbox(label="Job description", lines=12, max_lines=30,
                                  placeholder="Paste the full job advertisement here...")
            job_url = gr.Textbox(label="Job advertisement URL", visible=False, placeholder="https://company.com/careers/job-123",
                                 info="Public pages only. LinkedIn job pages are never fetched automatically - paste the text instead.")
        with gr.Group(elem_classes="cm-card"):
            gr.Markdown("## 2 · Professional profile")
            prof_mode = gr.Radio(["CV Text", "LinkedIn Profile Text"], value="CV Text", show_label=False)
            prof_text = gr.Textbox(label="CV text", lines=12, max_lines=30, placeholder="Paste your CV here...")
            li_url = gr.Textbox(label="LinkedIn profile URL (optional, reference only)", placeholder="https://www.linkedin.com/in/your-name",
                                info="Used only as a reference on your letter. It is never visited - paste your profile text above.")
        with gr.Group(elem_classes="cm-card"):
            gr.Markdown("## 3 · Application details")
            with gr.Row():
                company = gr.Textbox(label="Company name *", placeholder="e.g. Northwind Energy")
                title_in = gr.Textbox(label="Job title (optional)", info="Used only if the title cannot be found in the advertisement.")
        with gr.Group(elem_classes="cm-card"):
            gr.Markdown("## 4 · AI model")
            model_dd = gr.Dropdown(ctx.choices(), value=AUTO_VALUE, label="Model", info="Only free models are offered. No paid fallback exists.")
            model_info = gr.Markdown(f"Selected: **{ctx.registry.describe(AUTO_VALUE)}**")
            if not ctx.registry.catalog_ok:
                gr.Markdown("_Model catalogue could not be retrieved; using the configured default._")
        with gr.Group(elem_classes="cm-card"):
            gr.Markdown(PRIVACY_NOTICE)
            ack = gr.Checkbox(label=ACK_LABEL)
            access = gr.Textbox(label="Access code", type="password", visible=bool(s.app_access_code))
        analyze_btn = gr.Button("ANALYZE & GENERATE", variant="primary", size="lg", elem_id="analyze-btn")
        status_html = gr.HTML()

        with gr.Column(visible=False) as results:
            warn_html = gr.HTML()
            with gr.Tabs():
                with gr.Tab("CV Keywords & Skills"):
                    kw_html = gr.HTML()
                    with gr.Accordion("Copy-ready plain text (editable)", open=False):
                        kw_text = gr.Textbox(show_label=False, lines=14, max_lines=40, interactive=True)
                    copy_kw = gr.Button("Copy Recommendations")
                    dl_kw = gr.Button("Download Keywords & Skills (.DOCX)")
                with gr.Tab("Cover Letter"):
                    letter = gr.Textbox(label="Cover letter (editable)", lines=24, max_lines=50, interactive=True)
                    with gr.Row():
                        copy_letter = gr.Button("Copy Cover Letter")
                        regen = gr.Button("Regenerate Cover Letter")
                        dl_letter = gr.Button("Download Cover Letter (.DOCX)")
            dl_all = gr.Button("Download Complete Report (.DOCX)", variant="secondary")
            file_out = gr.File(label="Your download (deleted automatically within minutes)", visible=False)

        # ---- interactions
        job_mode.change(lambda m: (gr.update(visible=m == "Paste Job Description"), gr.update(visible=m != "Paste Job Description")),
                        job_mode, [job_text, job_url])
        prof_mode.change(lambda m: gr.update(label="CV text" if m == "CV Text" else "LinkedIn profile text",
                                             placeholder="Paste your CV here..." if m == "CV Text" else "Paste your LinkedIn About, Experience and Skills text here..."),
                         prof_mode, prof_text)
        model_dd.change(lambda v: f"Selected: **{ctx.pick(v)[2]}**", model_dd, model_info)

        def analyze(jm, jt, ju, pm, pt, lu, comp, ttl, sel, ack_v, code, request: gr.Request):
            hide = gr.update(visible=False)
            keep = (gr.update(),) * 4

            def err(text, kind="err"):
                return (_m(kind, text), gr.update(), gr.update(), gr.update(), hide, None, None, "")

            try:
                if not iv.check_access_code(code, s.app_access_code):
                    yield err("Invalid access code."); return
                if not ack_v:
                    yield err("Please read the privacy notice and tick the acknowledgement box before continuing."); return
                missing = []
                comp = iv.sanitize_text(comp)
                if not comp:
                    missing.append("Company name")
                pt = iv.sanitize_text(pt)
                if not pt:
                    missing.append("CV / LinkedIn profile text")
                if jm == "Paste Job Description":
                    jt = iv.sanitize_text(jt)
                    if not jt:
                        missing.append("Job description")
                elif not (ju or "").strip():
                    missing.append("Job advertisement URL")
                if missing:
                    yield err("Please complete the required field(s): " + ", ".join(missing) + ". Your input has been kept."); return
                if len(comp) > 120:
                    yield err("Company name is too long (maximum 120 characters)."); return
                if iv.looks_like_only_url(pt):
                    yield err("A profile link on its own cannot be read. Please paste your CV or LinkedIn profile text. Links are never visited."); return
                if jm != "Paste Job Description":
                    yield (_m("info", "Retrieving the job advertisement..."), *keep, hide, None, None, "")
                    jt = iv.fetch_job_page(ju, s.fetch_timeout_seconds, s.fetch_max_bytes, s.fetch_max_redirects)
                iv.validate_length(jt, s.max_job_chars, "The job description", 80)
                iv.validate_length(pt, s.max_cv_chars, "The CV text", 80)
                lu = (lu or "").strip()
                if lu:
                    if not iv.is_linkedin_url(lu) or "/in/" not in lu:
                        yield err("The LinkedIn profile URL does not look like a LinkedIn profile link. Leave it empty or correct it."); return
                cid = _client_id(request)
                ctx.limiter.check(cid)
            except iv.ValidationError as e:
                yield err(str(e)); return
            except RateLimitExceeded as e:
                yield err(str(e), "warn" if False else "err"); return
            except Exception as e:  # noqa: BLE001 - never leak internals
                log.error("Pre-processing failure: %s", type(e).__name__)
                yield err("Something went wrong while checking your input. Please try again."); return

            engine, model, label, is_mock = ctx.pick(sel)
            if not ctx.limiter.acquire_slot():
                ctx.limiter.release_credit(cid)
                yield err("The service is busy with other requests. Please try again in a minute."); return
            msgs: list[str] = []
            try:
                yield (_m("info", "Starting analysis..."), *keep, hide, None, None, "")
                bundle = engine.analyse(jt, pt, comp, ttl or "", model, progress=msgs.append, model_label=label)
                if lu:
                    bundle.cv_info["linkedin"] = lu
                out = engine.generate(bundle, model, TASK_BOTH)
                report = kg.ReportData(bundle.job_title, comp, bundle.relevance, kg.group(out.result.recommendations), label, is_mock)
                letter_text = build_letter_text(bundle.cv_info, comp, bundle.job_title, out.result.cover_letter.subject_line,
                                                out.result.cover_letter.paragraphs)
                warns = list(out.warnings)
                if not bundle.cv_info.get("name"):
                    warns.append("Your name could not be detected in the CV; replace [Your Name] in the letter.")
                if bundle.title_source == "manual":
                    warns.append("The job title was not found in the advertisement, so the title you entered was used.")
                warn_block = "".join(f'<div class="cm-warn">{_esc(w)}</div>' for w in warns)
                yield (_m("ok", f"Done. Position identified: {bundle.job_title}. Model: {label}."), kg.to_html(report),
                       kg.to_plain_text(report), letter_text, gr.update(visible=True), bundle, report, warn_block)
            except MissingJobTitle:
                ctx.limiter.release_credit(cid)
                yield err("We could not identify the job title in the advertisement. Please type it into the optional 'Job title' field and run again.")
            except ProviderError as e:
                yield err(e.user_message)
            except InvalidAIResponse:
                yield err("The AI model returned a response that could not be validated, even after one correction attempt. Please try again or choose another model.")
            except Exception as e:  # noqa: BLE001
                log.error("Analysis failure: %s", type(e).__name__)
                yield err("An unexpected error occurred. Please try again.")
            finally:
                ctx.limiter.release_slot()

        analyze_btn.click(analyze, [job_mode, job_text, job_url, prof_mode, prof_text, li_url, company, title_in, model_dd, ack, access],
                          [status_html, kw_html, kw_text, letter, results, bundle_state, report_state, warn_html])

        def regenerate(bundle: AnalysisBundle | None, sel, current, request: gr.Request):
            if bundle is None:
                return gr.update(), _m("err", "Run an analysis first.")
            cid = _client_id(request)
            try:
                ctx.limiter.check(cid)
            except RateLimitExceeded as e:
                return gr.update(), _m("err", str(e))
            engine, model, label, _ = ctx.pick(sel)
            if not ctx.limiter.acquire_slot():
                ctx.limiter.release_credit(cid)
                return gr.update(), _m("err", "The service is busy. Please try again shortly.")
            try:
                out = engine.generate(bundle, model, TASK_LETTER)
                text = build_letter_text(bundle.cv_info, bundle.company, bundle.job_title, out.result.cover_letter.subject_line,
                                         out.result.cover_letter.paragraphs)
                note = "".join(f"<br>{_esc(w)}" for w in out.warnings)
                return text, _m("ok", "Cover letter regenerated without repeating the CV analysis.") + (f'<div class="cm-warn">{note}</div>' if note else "")
            except ProviderError as e:
                return gr.update(), _m("err", e.user_message)
            except InvalidAIResponse:
                return gr.update(), _m("err", "The AI model returned an invalid response. Please try again.")
            except Exception as e:  # noqa: BLE001
                log.error("Regeneration failure: %s", type(e).__name__)
                return gr.update(), _m("err", "An unexpected error occurred. Please try again.")
            finally:
                ctx.limiter.release_slot()

        regen.click(regenerate, [bundle_state, model_dd, letter], [letter, status_html])

        def _download(kind: str, report, letter_text):
            if report is None:
                return gr.update(visible=False), _m("err", "Run an analysis first.")
            try:
                if kind == "kw":
                    data, name = docx_generator.build_keywords_docx(report), "CareerMatch_Keywords_and_Skills.docx"
                elif kind == "letter":
                    data, name = docx_generator.build_cover_letter_docx(letter_text or ""), "CareerMatch_Cover_Letter.docx"
                else:
                    data, name = docx_generator.build_report_docx(report, letter_text or ""), "CareerMatch_Complete_Report.docx"
                return gr.update(value=ctx.files.write_bytes(name, data), visible=True), _m("ok", "Your Word document is ready below.")
            except Exception as e:  # noqa: BLE001
                log.error("DOCX failure: %s", type(e).__name__)
                return gr.update(visible=False), _m("err", "The Word document could not be created. Please try again.")

        dl_kw.click(lambda r, l: _download("kw", r, l), [report_state, letter], [file_out, status_html])
        dl_letter.click(lambda r, l: _download("letter", r, l), [report_state, letter], [file_out, status_html])
        dl_all.click(lambda r, l: _download("all", r, l), [report_state, letter], [file_out, status_html])

        copy_js = "(t) => { if (navigator.clipboard) { navigator.clipboard.writeText(t); } }"
        copy_kw.click(None, [kw_text], None, js=copy_js)
        copy_letter.click(None, [letter], None, js=copy_js)
        demo.load(None, None, None, js="() => { document.body.classList.remove('dark'); }")
    demo.queue(default_concurrency_limit=s.max_concurrent_analyses, max_size=20)
    return demo


def create_app(settings: Settings | None = None, provider: LLMProvider | None = None) -> FastAPI:
    settings = settings or load_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ctx = AppContext(settings, provider)
    app = FastAPI(title="CareerMatch AI", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "provider": ctx.provider.name}

    return gr.mount_gradio_app(app, build_ui(ctx), path="/", allowed_paths=[str(ctx.files.base)])


if __name__ == "__main__":
    import uvicorn

    cfg = load_settings()
    uvicorn.run(create_app(cfg), host="0.0.0.0", port=cfg.port, log_level="warning")
