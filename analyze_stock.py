from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from dotenv import load_dotenv

load_dotenv()

from llm import LLMError
from models import SignalBundle, SignalResult
from synthesizer import synthesize_batch
from notifier import notify_console, notify_telegram
from signals.news import fetch_news_signal
from signals.technical import fetch_technical_signal
from signals.fundamentals import fetch_fundamentals_signal
from signals.social import fetch_social_signal


def _bundle_path(directory: str, ticker: str) -> str:
    safe = ticker.replace("/", "_").replace("^", "_")
    return os.path.join(directory, f"{safe}.json")


def _save_bundle(bundle: SignalBundle, ticker: str, directory: str) -> None:
    os.makedirs(directory, exist_ok=True)
    path = _bundle_path(directory, ticker)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(bundle.model_dump_json(indent=2))
    print(f"[bundle] Saved {ticker} → {path}")


def _load_bundle(ticker: str, directory: str) -> SignalBundle | None:
    path = _bundle_path(directory, ticker)
    try:
        with open(path, encoding="utf-8") as fh:
            return SignalBundle.model_validate_json(fh.read())
    except FileNotFoundError:
        return None


def _fetch_bundle(ticker: str) -> SignalBundle:
    return SignalBundle(
        news=fetch_news_signal(ticker),
        technical=fetch_technical_signal(ticker),
        fundamentals=fetch_fundamentals_signal(ticker),
        social=fetch_social_signal(ticker),
    )


def _write_signals_json(path: str, results: list[SignalResult]) -> None:
    """Merge new results into existing signals.json, replacing matching tickers."""
    existing: dict[str, dict] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            existing = {s["ticker"]: s for s in json.load(fh).get("signals", [])}
    except (FileNotFoundError, KeyError, json.JSONDecodeError):
        pass

    for r in results:
        existing[r.ticker] = r.model_dump()

    payload = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "signals": list(existing.values()),
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"[signals] Written {len(existing)} signal(s) to {path} ({len(results)} updated)")


def main(
    tickers: list[str],
    output_json: str | None = None,
    save_bundles: str | None = None,
    load_bundles: str | None = None,
) -> int:
    bundles: dict[str, SignalBundle] = {}
    for ticker in tickers:
        try:
            bundle = _load_bundle(ticker, load_bundles) if load_bundles else None
            if bundle:
                print(f"[bundle] Loaded {ticker} from cache")
            else:
                bundle = _fetch_bundle(ticker)
                if save_bundles:
                    _save_bundle(bundle, ticker, save_bundles)
            bundles[ticker] = bundle
        except Exception as exc:
            print(f"ERROR [{ticker}]: {exc}")

    if not bundles:
        print("ERROR: no ticker data could be fetched; signals left unchanged")
        return 1

    try:
        results = synthesize_batch(bundles)
    except LLMError as exc:
        print(f"ERROR: analysis failed, signals left unchanged: {exc}")
        return 1

    # Write before notifying so a notifier error cannot lose the day's analysis.
    if output_json is not None:
        _write_signals_json(output_json, results)

    for result in results:
        notify_console(result)
        notify_telegram(result)

    analyzed = {r.ticker for r in results}
    skipped = [t for t in dict.fromkeys(tickers) if t not in analyzed]
    if skipped:
        print(f"WARNING: no new result for {len(skipped)} ticker(s), previous values kept: {' '.join(skipped)}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Analyze stock tickers and output signals.")
    parser.add_argument("tickers", nargs="+", metavar="TICKER")
    parser.add_argument("--output-json", metavar="PATH", default=None,
                        help="Write signals.json to this path")
    parser.add_argument("--save-bundles", metavar="DIR", default=None,
                        help="Save raw signal bundles to DIR/<TICKER>.json after fetching")
    parser.add_argument("--load-bundles", metavar="DIR", default=None,
                        help="Load raw signal bundles from DIR/<TICKER>.json, skip fetching")
    args = parser.parse_args()
    sys.exit(main(args.tickers, output_json=args.output_json,
                  save_bundles=args.save_bundles, load_bundles=args.load_bundles))
