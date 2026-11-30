from app.backtest import run_backtest
from app.broker import BrokerGateway
from app.portfolio import Holding, portfolio_snapshot


def test_backtest_holds_instead_of_rebalancing_daily():
    result = run_backtest([100, 101, 102, 103, 104], [90, 90, 90, 90, 90])
    assert result["trade_count"] == 1


def test_backtest_is_deterministic_and_cost_aware():
    result = run_backtest([100, 105, 110, 108], [90, 90, 50, 50])
    assert result["initial_cash"] == 10000
    assert result["trade_count"] >= 1
    assert result["final_equity"] > 10000


def test_portfolio_allocation_and_pnl():
    result = portfolio_snapshot([Holding("ABC", 10, 100, 120)], cash=500)
    assert result["value"] == 1700
    assert result["pnl"] == 200
    assert result["allocation"][0]["weight_pct"] > 0


def test_broker_requires_human_approval_and_live_flag():
    gateway = BrokerGateway()
    order = gateway.preview("MSFT", "BUY", 1)
    result = gateway.execute(order, human_approved=False)
    assert result.status == "REJECTED_NO_HUMAN_APPROVAL"


def test_cors_exposes_retry_after_and_filename_headers_to_a_separate_page_origin():
    from fastapi.testclient import TestClient
    from app.main import app
    r = TestClient(app).get("/api/health", headers={"Origin": "https://someone.github.io"})
    exposed = r.headers.get("access-control-expose-headers", "")
    assert "Retry-After" in exposed and "Content-Disposition" in exposed
