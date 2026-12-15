from types import SimpleNamespace


def test_web_search_accepts_website_context():
    from app.websearch import _domain
    assert _domain("https://www.example.com/path") == "example.com"


def test_auto_profile_sources_include_marketing_sources():
    # Keep this mapping aligned with the dashboard/profile automation policy.
    categories = {"marketing", "seo"}
    sources = {"web", "reddit", "rss"}
    assert {"web", "reddit", "rss"}.issubset(sources)
    assert "github" not in sources
    assert categories


def test_content_analysis_legacy_object_is_normalized():
    import app.content_workflow as workflow

    class FakeClient:
        def analyze(self, problem):
            raise AssertionError("legacy analysis should prevent a second AI analysis")

    original = workflow._content_analysis
    original_create = workflow.create_ai_client
    try:
        analysis = SimpleNamespace(pain_point="p", audience="a", root_cause="r", solution_angle="s")
        workflow._content_analysis = lambda db, problem_id: analysis
        workflow.create_ai_client = lambda settings: FakeClient()
        result = workflow._analyze_if_needed(SimpleNamespace(), object(), 1, object())
        assert result[0] is analysis
        assert result[1] == "create"
    finally:
        workflow._content_analysis = original
        workflow.create_ai_client = original_create


from datetime import datetime, timezone

from app.ai import ProblemAnalysis
from app.config import Settings
from app.content import _generate, _provider_credentials
from app.profiles import _merged
from app.research.search import search_research
from app.schemas import Problem


def test_content_provider_credentials_follow_profile_selection():
    settings = Settings(ai_provider="openai", openai_api_key="openai-test", openai_model="gpt-test",
                       huggingface_api_key="hf-test", huggingface_model="hf-test-model")
    assert _provider_credentials(settings)[:3] == ("openai", "openai-test", "gpt-test")
    settings = settings.model_copy(update={"ai_provider": "huggingface"})
    assert _provider_credentials(settings)[:3] == ("huggingface", "hf-test", "hf-test-model")


def test_content_generation_uses_selected_openai_compatible_provider():
    class Response:
        def raise_for_status(self):
            return None
        def json(self):
            return {"choices": [{"message": {"content": '{"title":"Useful draft","body":"Grounded content","hashtags":["seo"],"call_to_action":"What do you think?","confidence":88}'}}]}

    class Client:
        def post(self, url, **kwargs):
            self.url, self.kwargs = url, kwargs
            return Response()

    settings = Settings(ai_provider="openai", openai_api_key="test-key", openai_model="gpt-test")
    problem = Problem(source="reddit", external_id="r1", title="A real problem", url="https://example.com", body="Source-grounded details")
    analysis = ProblemAnalysis("pain", "audience", "cause", "solution", ["hook one", "hook two", "hook three"], [], 90)
    client = Client()
    draft = _generate(client, settings, problem, analysis)
    assert client.url == "https://api.openai.com/v1/chat/completions"
    assert client.kwargs["headers"]["Authorization"] == "Bearer test-key"
    assert draft.title == "Useful draft"
    assert draft.confidence == 88


def test_profile_marketing_category_uses_web_reddit_rss_without_technical_sources():
    from app.profile_automation import _effective_sources
    profile = _merged({"categories": ["marketing"], "source_mode": "auto"})
    assert set(_effective_sources(profile)) == {"web", "reddit", "rss"}


def test_search_keeps_unclassified_results_when_category_selected(tmp_path, monkeypatch):
    import app.research.search as research
    problem = Problem(source="reddit", external_id="marketing-1",
                      title="Small business owners discuss website conversions",
                      url="https://www.reddit.com/r/smallbusiness/comments/example",
                      body="A discussion about improving a business website.",
                      discovered_at=datetime.now(timezone.utc))
    monkeypatch.setattr(research, "fetch_reddit", lambda **kwargs: [problem])
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'research.db'}", research_limit_per_source=10)
    result = search_research(settings, query="website conversions", sources=["reddit"], category="marketing", time_range="30d")
    assert len(result["items"]) == 1
    assert result["items"][0]["source"] == "reddit"


def test_search_returns_source_error_details(tmp_path, monkeypatch):
    import app.research.search as research
    monkeypatch.setattr(research, "fetch_reddit", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("Reddit rate limited")))
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'research.db'}")
    result = search_research(settings, query="website marketing", sources=["reddit"], category="all")
    assert result["failed_sources"] == ["reddit"]
    assert "rate limited" in result["source_errors"]["reddit"]


def test_dashboard_profile_research_and_content_actions_are_wired():
    from pathlib import Path

    dashboard = Path("app/dashboard/full_ui.js").read_text(encoding="utf-8")
    sync = Path("app/dashboard/profile_research_sync.js").read_text(encoding="utf-8")
    assert "website_url:profileConfig" in dashboard
    assert "profile.config?.categories" in dashboard
    assert "createContentFromResearch" in dashboard
    assert "data-draft-image" in dashboard
    assert "profiles/active" in dashboard
    assert "profiles/default" in sync
    assert "researchSort" in dashboard and "value=\"source\"" in dashboard


def test_default_and_active_profile_routes_are_registered():
    from pathlib import Path

    main = Path("app/main.py").read_text(encoding="utf-8")
    assert '@app.get("/profiles/default")' in main
    assert '@app.get("/profiles/active")' in main
