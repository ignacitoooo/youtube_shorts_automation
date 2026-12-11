#!/usr/bin/env python3

import csv
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError


# ============================================================
# CONFIGURATION
# ============================================================

FEEDS = [
    ("NIH News Releases", "https://www.nih.gov/news-releases/feed.xml"),
    ("NIH Research Matters", "https://www.nih.gov/nih-research-matters/feed.xml"),
    ("NIH News in Health", "https://newsinhealth.nih.gov/rss"),
    ("ScienceDaily Health and Medicine", "https://www.sciencedaily.com/rss/health_medicine.xml"),
    ("BBC Health", "https://feeds.bbci.co.uk/news/health/rss.xml"),
    ("NPR Health", "https://feeds.npr.org/1128/rss.xml"),
]

HISTORY = Path(os.getenv("HISTORY_FILE", "data/historial_videos.csv"))
PENDING_FILE = Path(os.getenv("PENDING_FILE", "data/pendientes_publicacion.json"))
VIDEO_DIR = Path(os.getenv("VIDEO_WORKDIR", "MoneyPrinterTurbo"))
UPLOAD_DIR = VIDEO_DIR / "upload_queue"

HISTORY_FIELDS = [
    "date_utc",
    "topic",
    "title",
    "video_id",
    "video_url",
    "source_urls",
]


# ============================================================
# GENERAL HELPERS
# ============================================================

def require_env(*names):
    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Missing GitHub secrets: " + ", ".join(missing)
        )


def clean_text(value):
    value = html.unescape(value or "")
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def normalize(value):
    value = (value or "").lower()
    value = re.sub(r"[^a-z0-9 ]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def load_history():
    HISTORY.parent.mkdir(parents=True, exist_ok=True)

    if not HISTORY.exists():
        with HISTORY.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=HISTORY_FIELDS)
            writer.writeheader()

    with HISTORY.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


# ============================================================
# HEALTH RESEARCH FEEDS
# ============================================================

def fetch_feed(label, url):
    print(f"Reading research feed: {label}")

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "TheHealthyYears404/1.0"}
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except Exception as exc:
        print(f"WARNING: Could not read {label}: {exc}")
        return []

    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        print(f"WARNING: Invalid feed: {label}")
        return []

    items = []

    # RSS
    for node in root.findall(".//item"):
        title = clean_text(node.findtext("title", ""))
        link = clean_text(node.findtext("link", ""))
        summary = clean_text(node.findtext("description", ""))
        published = clean_text(node.findtext("pubDate", ""))

        if title and link:
            items.append({
                "source": label,
                "title": title,
                "url": link,
                "published": published,
                "summary": summary[:1800],
            })

    # Atom
    namespace = {"atom": "http://www.w3.org/2005/Atom"}

    for node in root.findall(".//atom:entry", namespace):
        title = clean_text(
            node.findtext("atom:title", "", namespace)
        )

        link_node = node.find("atom:link", namespace)
        link = link_node.get("href", "") if link_node is not None else ""

        summary = clean_text(
            node.findtext("atom:summary", "", namespace)
        )

        published = clean_text(
            node.findtext("atom:published", "", namespace)
        )

        if title and link:
            items.append({
                "source": label,
                "title": title,
                "url": link,
                "published": published,
                "summary": summary[:1800],
            })

    print(f"Found {len(items)} articles in {label}")
    return items


def get_research():
    articles = []

    for label, url in FEEDS:
        articles.extend(fetch_feed(label, url))

    unique = {article["url"]: article for article in articles}
    result = list(unique.values())

    print(f"Total unique research articles: {len(result)}")

    for article in result:
        print(f"- [{article['source']}] {article['title']}")

    if len(result) < 3:
        raise RuntimeError(
            "Not enough health research articles were retrieved. "
            "No videos will be uploaded."
        )

    return result[:60]


# ============================================================
# GEMINI + GROK COLLABORATION
# ============================================================

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GROK_MODEL = os.getenv("GROK_MODEL", "grok-4.7")


def post_json(url, payload, headers, timeout=300, max_attempts=6):
    """POST JSON with bounded retries for temporary provider/network failures."""
    request_data = json.dumps(payload).encode("utf-8")
    retryable_statuses = {408, 429, 500, 502, 503, 504}
    last_error = None

    for attempt in range(1, max_attempts + 1):
        request = urllib.request.Request(
            url,
            data=request_data,
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))

        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            last_error = exc
            if exc.code not in retryable_statuses or attempt == max_attempts:
                raise RuntimeError(
                    f"AI provider HTTP {exc.code} after {attempt} attempt(s): {detail[:1200]}"
                ) from exc

            retry_after = exc.headers.get("Retry-After")
            try:
                wait_seconds = float(retry_after) if retry_after else min(90, 10 * (2 ** (attempt - 1)))
            except (TypeError, ValueError):
                wait_seconds = min(90, 10 * (2 ** (attempt - 1)))

        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            if attempt == max_attempts:
                raise RuntimeError(
                    f"AI provider network error after {attempt} attempts: {exc}"
                ) from exc
            wait_seconds = min(90, 10 * (2 ** (attempt - 1)))

        print(
            f"Temporary AI provider error; retrying in {wait_seconds:g}s "
            f"({attempt}/{max_attempts - 1})..."
        )
        time.sleep(wait_seconds)

    raise RuntimeError(f"AI provider request failed: {last_error}")


def gemini_text(prompt):
    """Use the configured Gemini model, then an official Flash-Lite fallback on capacity errors."""
    key = os.environ["GEMINI_API_KEY"]
    # Try independent stable Flash variants when Google reports temporary
    # capacity errors. The environment variable can override this ordered list.
    fallback_models = [
        model.strip()
        for model in os.getenv(
            "GEMINI_FALLBACK_MODELS",
            "gemini-3.5-flash-lite,gemini-3.7-flash"
        ).split(",")
        if model.strip() and model.strip() != GEMINI_MODEL
    ]
    models = [GEMINI_MODEL] + fallback_models
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    last_error = None

    for index, model in enumerate(models):
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            + model + ":generateContent"
        )
        try:
            print(f"Requesting Gemini model: {model}")
            data = post_json(
                url,
                payload,
                {"x-goog-api-key": key},
                # Gemini can occasionally stall under shared capacity. Allow
                # three bounded attempts per model before switching to the next
                # configured model; the workflow itself has a four-hour ceiling.
                timeout=240,
                max_attempts=3,
            )
            candidates = data.get("candidates", [])
            if not candidates:
                raise RuntimeError(f"Gemini model {model} returned no candidate.")
            text = "".join(
                part.get("text", "")
                for part in candidates[0].get("content", {}).get("parts", [])
                if isinstance(part, dict)
            ).strip()
            if not text:
                raise RuntimeError(f"Gemini model {model} returned empty text.")
            print(f"Gemini response received from {model}.")
            return text
        except RuntimeError as exc:
            last_error = exc
            retryable_provider_error = any(
                marker in str(exc).lower()
                for marker in (
                    "http 408", "http 429", "http 500", "http 502", "http 503", "http 504",
                    "network error", "timed out", "timeout", "urlopen error",
                )
            )
            if not retryable_provider_error or index == len(models) - 1:
                raise
            print(
                f"Gemini model {model} is unavailable; switching to "
                f"{models[index + 1]} without using a paid provider."
            )
            time.sleep(10)

    raise RuntimeError(f"All configured Gemini models failed: {last_error}")


def grok_review(draft, articles):
    key = os.environ["XAI_API_KEY"]
    prompt = (
        "Act as a rigorous health-content editor. Review the draft below against "
        "the supplied source articles. Flag unsupported medical claims, causal "
        "overstatements, unsafe advice, repetition, weak hooks and unclear wording. "
        "Do not invent facts or sources. Return concise actionable feedback only.\n\n"
        "ARTICLES:\n" + json.dumps(articles, ensure_ascii=False)[:18000]
        + "\n\nDRAFT:\n" + json.dumps(draft, ensure_ascii=False)
    )
    data = post_json(
        "https://api.x.ai/v1/responses",
        {
            "model": GROK_MODEL,
            "input": [
                {"role": "system", "content": "You are a cautious medical-content reviewer. Never invent evidence."},
                {"role": "user", "content": prompt},
            ],
            "store": False,
            "max_output_tokens": 5000,
        },
        {"Authorization": "Bearer " + key},
        timeout=600,
    )
    texts = []
    for item in data.get("output", []):
        for part in item.get("content", []):
            if part.get("type") == "output_text":
                texts.append(part.get("text", ""))
    result = "\n".join(texts).strip()
    if not result:
        raise RuntimeError("Grok returned an empty review.")
    return result


def parse_gemini_json(text, stage):
    """Parse Gemini JSON, tolerating fences, prose, unquoted keys and trailing commas."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError(f"Gemini {stage} response did not contain a JSON object.")

    candidate = cleaned[start:end + 1]
    # Gemini occasionally emits JavaScript-style object keys or trailing commas.
    # Quote only bare property names immediately following an object/array delimiter.
    candidate = re.sub(
        r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:',
        r'\1"\2":',
        candidate,
    )
    candidate = re.sub(r",\s*([}\]])", r"\1", candidate)

    try:
        value = json.loads(candidate)
    except json.JSONDecodeError as exc:
        snippet = candidate[max(0, exc.pos - 100):exc.pos + 100].replace("\n", " ")
        raise RuntimeError(
            f"Gemini {stage} response was not valid JSON "
            f"(line {exc.lineno}, column {exc.colno}; near: {snippet!r})."
        ) from exc

    if not isinstance(value, dict):
        raise RuntimeError(f"Gemini {stage} response must be a JSON object.")
    return value


def ensure_content_shape(value, stage):
    if not isinstance(value.get("videos"), list) or len(value["videos"]) != 3:
        raise RuntimeError(f"Gemini {stage} response must contain exactly three videos.")
    if not isinstance(value.get("long_video"), dict):
        raise RuntimeError(f"Gemini {stage} response must contain a long_video object.")
    return value


def repair_content_json(raw_text, articles, stage):
    repair_prompt = (
        "Convert the response below into valid JSON only. Preserve its factual content and "
        "source URLs; do not add facts. Required exact shape: "
        '{"videos":[THREE objects with topic,title,script,visual_terms,description,tags,source_urls],'
        '"long_video":{"topic","title","script","visual_terms","description","tags","source_urls"}}. '
        "The long_video script must be 600-750 words. Return no Markdown fences or commentary.\n\n"
        "Allowed source articles and URLs:\n" + json.dumps(articles, ensure_ascii=False)
        + "\n\nMalformed response:\n" + (raw_text or "")[:24000]
    )
    print(f"Requesting one JSON-format repair for Gemini {stage} response...")
    repaired = parse_gemini_json(gemini_text(repair_prompt), stage + " repaired")
    return ensure_content_shape(repaired, stage + " repaired")


def call_openrouter(feed_items, history):
    """Compatibility name: Gemini drafts, Grok critiques, Gemini revises."""
    previous = [
        {"topic": row.get("topic", ""), "title": row.get("title", "")}
        for row in history[-500:]
    ]
    prompt = f"""
You write evidence-based YouTube Shorts for adults 50+, in natural American English.
EDITORIAL FOCUS: create fresh, useful videos for Americans aged 50+ around the
real concerns in the supplied research: heart health and blood pressure; joint,
back and knee pain; muscle loss, protein and strength; memory and brain health;
sleep; blood sugar, cholesterol and metabolism; bones and osteoporosis; hearing;
breathing; balance and fall prevention; bladder and digestive health; loneliness,
independence and healthy aging. Where supported by research, also cover practical
concerns such as medicine costs, healthcare decisions and scams targeting older
adults. Rotate across these pillars instead of forcing every video into one topic.
Use distinct audience concerns in each batch when the sources support them.
WINNING-TOPIC STRATEGY: prioritize stories with a strong reason to click for Americans 50+:
(1) a common problem they recognize immediately, (2) a surprising but well-supported finding,
(3) a practical test, mistake, habit or overlooked risk, and (4) a clear benefit they can understand.
Give extra consideration to angles that connect to demonstrated channel interest: muscle strength and
B12, protein needs after 50, artery/heart health, stiff knees and mobility, everyday food additives,
supplement safety and kidney health, and simple at-home mobility checks. Treat these as proven
interest signals, not topics to repeat automatically. Seek fresh adjacent angles and rotate health
domains. Prefer concrete, specific stories over generic "healthy aging" advice. When multiple
articles are available, choose the strongest three distinct viewer problems; do not simply follow
the newest articles or select three stories about supplements.
TITLE/CLICKABILITY RULES for every Short and the long video:
- Write a compelling, natural American-English headline that earns the click by making the viewer
  curious about a specific, relevant payoff.
- Prefer proven headline angles when supported: "The overlooked reason...", "One mistake...",
  "What changes after 50...", "Try this simple test...", "The surprising link between...",
  "What the research found about...". Vary structures; never use the same template repeatedly.
- Make the audience, problem or benefit clear. Use concrete nouns and meaningful specificity.
- Create an honest curiosity gap: reveal enough to make the value clear, but leave one useful
  question unanswered until the video. The video must resolve the promise early and clearly.
- Avoid vague titles, academic wording, bland labels, sensationalism, fearbait, false urgency,
  miracle language, unsupported "secret/danger/toxic" claims, and claims stronger than the source.
- Never invent numbers, patient counts, percentages, timeframes or causal relationships.
- Keep titles concise and mobile-readable (ideally 45-70 characters for Shorts); use title case
  naturally, not ALL CAPS. Do not simply copy an article headline.
- The title, first spoken hook and thumbnail/on-screen hook must reinforce the same promise,
  without repeating the exact same wording.
Never invent research or force a topic without a relevant supplied source.
Create exactly THREE distinct Shorts, each 70-95 spoken words (aim 78-90), in
natural American English for a US audience. Target 30-45 seconds at a clear,
unhurried narration pace. The first spoken sentence must work as a powerful
first-second hook: call out a recognizable problem, surprising supported fact,
specific risk or clear benefit. No greetings, introductions or throat-clearing.
Use a curiosity gap, but do not exaggerate, frighten, promise a cure or mislead.
Structure: first 1-2 seconds = hook; next 5 seconds = why the viewer should care;
middle = one clear, evidence-backed explanation; ending = a useful takeaway and
a specific question. Open a small curiosity loop early and resolve it before the
end. The ending may echo the opening to encourage a natural replay, but must not
withhold essential information. Include one brief, natural spoken subscription
invitation in every Short, tied to the value of the channel (for example, invite
viewers to subscribe for practical, evidence-based healthy-aging tips for adults
over 50). Place it around seconds 10-15 of the narration (roughly 25-35 spoken
words in), after the opening hook and initial reason to care but before the main
explanation is finished. Do NOT save the subscription request for the ending. Keep it conversational, never desperate or repetitive, and fit the
entire narration within 70-95 words. Provide 8-12 ordered Pexels search phrases. Include on_screen_hook (2-5 words) for large text at second zero and a specific pinned_comment question. Use a visually concrete, natural documentary style with deliberate visual variety: alternate relevant real people and everyday-life footage (roughly 2/3 of the sequence) with clear close-up details and simple educational visual assets (roughly 1/3), such as clean medical illustrations, anatomical line drawings, minimal diagrams or tasteful motion graphics when available in the stock library. For health concepts, prefer an understandable visual metaphor or labeled body-part illustration over unrelated lifestyle footage. Keep each search phrase specific to the exact narration beat; avoid generic stock-footage concepts and repeated visual motifs. The renderer uses Pexels stock, so never claim a custom illustration will be generated if no suitable stock asset exists. Avoid medical diagnosis, cures, invented statistics,
unsupported causal claims, and advice to change medication. Use only supplied
articles and exact source URLs. Include this disclaimer in every description:
"This video is for educational purposes only and is not a substitute for professional medical advice."
Each Short object must contain topic,title,script,visual_terms,description,tags,source_urls,on_screen_hook,pinned_comment. The long_video object must contain topic,title,script,visual_terms,description,tags,source_urls,thumbnail_text,pinned_comment.
Avoid these prior topics/titles: {json.dumps(previous, ensure_ascii=False)}
Research articles: {json.dumps(feed_items, ensure_ascii=False)}
Also create exactly ONE horizontal long-form video:
- 600-750 spoken words, approximately five minutes.
- A distinct topic not used by any Short.
- Open with a strong viewer-centered hook (no channel greeting or lengthy setup), then use 3-5 developed sections, practical takeaways and a concise conclusion.
- Use a high-click-intent, human title with a specific 50+ concern and an honest curiosity gap.
  Prefer a concrete question, overlooked factor, common mistake or practical outcome; keep it
  compelling and mobile-readable (ideally 45-70 characters). Do not copy the source headline,
  use generic wording, invent numbers or exaggerate the evidence. The opening hook and thumbnail
  must deliver on the title's promise; thumbnail_text should add a new curiosity cue, not repeat it.
- Include thumbnail_text of 2-4 short words for a clean, high-contrast mobile thumbnail; do not repeat the full title.
- Evidence-based health education for adults 50+; no diagnosis, cure claims, invented statistics or medication changes.
- Include one warm, concise spoken invitation to subscribe for more practical, evidence-based healthy-aging guidance, naturally near the conclusion.
- Use only supplied articles and exact source URLs.
- Include 12-18 ordered Pexels visual search phrases, description, tags, thumbnail_text (2-4 words) and a suggested pinned_comment question.
- Required long_video fields: topic,title,script,visual_terms,description,tags,source_urls.
Return JSON only in the shape {{"videos":[...],"long_video":{{...}}}}.
"""
    print("Gemini is drafting three health Shorts...")
    draft_text = gemini_text(prompt)
    try:
        draft = ensure_content_shape(parse_gemini_json(draft_text, "draft"), "draft")
    except RuntimeError:
        draft = repair_content_json(draft_text, feed_items, "draft")

    if os.getenv("GROK_REVIEW_ENABLED", "false").strip().lower() in {"1", "true", "yes"}:
        require_env("XAI_API_KEY")
        print("Grok is reviewing medical accuracy, clarity and retention...")
        review = grok_review(draft, feed_items)
    else:
        review = (
            "Grok review skipped: GROK_REVIEW_ENABLED is false. "
            "Do not treat this as an independent medical review."
        )
        print("Grok review is disabled to prevent unexpected API charges.")

    print("Gemini is preparing the final scripts...")
    final_prompt = (
        "Apply the broad 50+ audience pillars: heart and blood pressure, joint pain, muscle and protein, "
        "memory and brain health, sleep, blood sugar and cholesterol, bones, hearing, breathing, "
        "balance, bladder and digestive health, loneliness, independence, healthcare costs and scams "
        "targeting older adults when supported by the supplied articles. Rotate topics; do not force "
        "protein into every batch. Keep visuals documentary, concrete and varied. For Shorts, request an ordered visual sequence that alternates real-life footage with relevant close-ups and simple medical illustration/diagram/motion-graphic search phrases when available; every visual must explain the current spoken beat, not merely decorate it. "
        "Revise using reviewer feedback when available. Select topics using the winning-topic strategy: "
        "recognizable 50+ problem, surprising source-backed insight, practical test/mistake/habit, "
        "and a clear viewer payoff. Give weight to demonstrated channel interest in muscle/B12, "
        "protein after 50, arteries/heart health, knee mobility, food additives, supplement/kidney "
        "safety and at-home mobility tests, but find fresh adjacent angles and rotate domains. "
        "Write titles with specific audience relevance and an honest curiosity gap; vary headline "
        "structures, avoid generic or academic wording, and never exaggerate or invent numbers. "
        "The title, first spoken hook and thumbnail/on-screen text must align and deliver on one promise. "
        "Make the first spoken line compelling immediately, create curiosity without deception, deliver a useful payoff before the end, "
        "and close with a specific audience question plus a natural replay-friendly line. "
        "Include a short, natural spoken invitation to subscribe for practical, evidence-based "
        "health tips for adults over 50, without sounding pushy. Place it around seconds 10-15 "
        "(roughly 25-35 spoken words in), after the hook and initial reason to care, not at the ending. "
        "Keep it within the 70-95 word limit. "
        "Preserve the 2-5 word on-screen hook and pinned-comment question. Keep exactly three Shorts "
        "and exactly one long_video. Shorts must be 70-95 words (aim 78-90), designed for 30-45 "
        "seconds at a clear pace, with no introductions, immediate hooks, specific comment questions, "
        "on-screen hook text and pinned-comment questions. The long_video must be "
        "600-750 words for approximately five minutes of narration, with fields "
        "topic,title,script,visual_terms,description,tags,source_urls. Use only exact source URLs "
        "present in supplied articles. Do not introduce unsupported claims. Return JSON only.\n\n"
        "ARTICLES:\n" + json.dumps(feed_items, ensure_ascii=False)
        + "\n\nDRAFT:\n" + json.dumps(draft, ensure_ascii=False)
        + "\n\nGROK REVIEW:\n" + review
    )
    final_text = gemini_text(final_prompt)
    try:
        result = ensure_content_shape(parse_gemini_json(final_text, "final"), "final")
    except RuntimeError:
        result = repair_content_json(final_text, feed_items, "final")
    return result


# ============================================================
# CHECK NEW TOPICS
# ============================================================

def repair_long_video_script(item, feed_items, valid_urls):
    """Append a source-grounded continuation; never rely on a full-script rewrite."""
    articles_by_url = {
        article["url"]: article
        for article in feed_items
        if article.get("url") in valid_urls
    }
    if not articles_by_url or not valid_urls:
        raise RuntimeError(
            f"Cannot repair long video without verified supplied sources: {item.get('title', 'untitled')}"
        )

    script = item["script"].strip()
    for attempt in range(1, 6):
        current_words = len(re.findall(r"\b[\w'-]+\b", script))
        if 600 <= current_words <= 750:
            item["script"] = script
            item["source_urls"] = list(valid_urls)
            print(f"Long video script repaired: {current_words} words; verified sources preserved.")
            return item
        if current_words > 750:
            raise RuntimeError(
                f"Long video script has {current_words} words after repair; expected 600-750. Nothing will be uploaded."
            )

        # Aim for a modest addition. The previous 120-word minimum caused
        # overshoots when Gemini returned a much longer continuation than requested.
        target_addition = max(100, min(180, 680 - current_words))
        prompt = (
            "Continue the narration below. Do NOT rewrite or summarize the existing script. "
            "Return JSON only with exactly one string field named continuation. "
            f"Write approximately {target_addition} new words, as 1-2 coherent paragraphs, "
            "that can be appended directly to the end of the existing narration. "
            f"The completed combined script should be about 650-690 words. "
            f"Keep the continuation under {max(1, 750 - current_words)} words; "
            "the completed script must never exceed 750 words. "
            "Add useful explanation, context, practical implications and a natural conclusion. "
            "Use ONLY facts explicitly supported by the verified source articles below. "
            "Do not invent statistics, diagnoses, cures, causal claims or medication advice. "
            "Do not repeat existing points or add, remove or change sources. "
            "If the sources do not support more detail, explain relevant limitations rather than inventing facts.\n\n"
            "TITLE: " + item["title"] + "\n"
            "TOPIC: " + item["topic"] + "\n"
            "VERIFIED SOURCE ARTICLES:\n"
            + json.dumps(list(articles_by_url.values()), ensure_ascii=False)
            + "\n\nEXISTING SCRIPT (continue from its ending):\n" + script
        )
        print(
            f"Requesting evidence-based long-video continuation ({attempt}/5); "
            f"current length: {current_words} words."
        )
        repaired = parse_gemini_json(
            gemini_text(prompt),
            f"Long video continuation {attempt}"
        )
        continuation = repaired.get("continuation")
        if not isinstance(continuation, str) or not continuation.strip():
            print("Gemini returned no usable continuation.")
            continue

        # Enforce the hard word limit locally: Gemini can exceed its requested
        # length substantially. Keep only complete sentences that fit the budget.
        max_additional_words = 750 - current_words
        sentences = re.split(r"(?<=[.!?])\s+", continuation.strip())
        accepted_parts = []
        accepted_count = 0
        for sentence in sentences:
            sentence_count = len(re.findall(r"\b[\w'-]+\b", sentence))
            if accepted_count + sentence_count > max_additional_words:
                break
            accepted_parts.append(sentence)
            accepted_count += sentence_count

        bounded_continuation = " ".join(accepted_parts).strip()
        if not bounded_continuation:
            print("Gemini continuation did not fit the remaining word budget.")
            continue

        script = script + "\n\n" + bounded_continuation
        new_count = len(re.findall(r"\b[\w'-]+\b", script))
        print(f"Combined long-video script now has {new_count} words after enforcing the 750-word limit.")
        if 600 <= new_count <= 750:
            item["script"] = script
            item["source_urls"] = list(valid_urls)
            print("Long video continuation accepted; verified sources preserved.")
            return item

    final_count = len(re.findall(r"\b[\w'-]+\b", script))
    raise RuntimeError(
        f"Gemini could not produce a 600-750 word long video after five continuation attempts; "
        f"final count: {final_count}. Nothing will be uploaded."
    )

def validate_long_video(result, feed_items, history, shorts):
    item = result.get("long_video")
    # Topic is classification metadata; use the title as a fallback if omitted.
    if isinstance(item, dict) and not item.get("topic") and item.get("title"):
        item["topic"] = item["title"].strip()
        print(f"Derived missing long-video topic from title: {item['title']}")
    required = ["topic", "title", "script", "visual_terms", "description", "source_urls", "tags"]
    if not isinstance(item, dict) or not all(item.get(key) for key in required):
        raise RuntimeError("Gemini did not provide a complete long_video object.")

    allowed_urls = {article["url"] for article in feed_items}
    short_topics = {normalize(short.get("topic", "")) for short in shorts}
    old_topics = {normalize(row.get("topic", "")) for row in history}
    excluded_topics = short_topics | old_topics

    # Gemini can occasionally ignore the distinct-topic instruction. Ask it for
    # a genuinely different long-form concept instead of aborting the workflow.
    for attempt in range(1, 6):
        topic = normalize(item.get("topic", ""))
        if topic and topic not in excluded_topics:
            break
        print(f"Long video topic duplicates a Short or previous publication; requesting a new topic ({attempt}/5).")
        prompt = (
            "Create ONE replacement horizontal YouTube health video for adults 50+ in natural American English. "
            "Its topic AND title must be clearly distinct from every excluded topic/title below and from one another. "
            "Do not merely rephrase an excluded topic. Choose a different evidence-based health subject supported "
            "by the supplied articles. Return JSON only with one object named long_video containing exactly these "
            "fields: topic,title,script,visual_terms,description,tags,source_urls. "
            "The spoken script must be 600-750 words. Include 12-18 useful ordered Pexels visual search phrases. "
            "Use only exact source URLs from the supplied articles. Do not invent facts, statistics, diagnoses, "
            "cures, causal claims or medication advice. Include the educational medical disclaimer in description.\n\n"
            "EXCLUDED TOPICS AND TITLES:\n" + json.dumps({
                "topics": sorted(excluded_topics),
                "previous_publications": [
                    {"topic": row.get("topic", ""), "title": row.get("title", "")}
                    for row in history[-500:]
                ],
                "shorts": [{"topic": s.get("topic", ""), "title": s.get("title", "")} for s in shorts],
            }, ensure_ascii=False)
            + "\n\nSUPPLIED SOURCE ARTICLES:\n"
            + json.dumps(feed_items, ensure_ascii=False)
        )
        replacement = parse_gemini_json(gemini_text(prompt), f"replacement long video {attempt}")
        candidate = replacement.get("long_video", replacement)
        if not isinstance(candidate, dict) or not all(candidate.get(key) for key in required):
            raise RuntimeError("Gemini did not provide a complete replacement long_video object.")
        item = candidate
    topic = normalize(item.get("topic", ""))
    sources = item.get("source_urls")
    valid_sources = (
        [url for url in sources if url in allowed_urls]
        if isinstance(sources, list) else []
    )

    # Recovery path: if Gemini ignores exclusions or returns bad URLs, generate
    # one long video at a time from a single exact feed article. Validation is
    # still strict: the returned URL must exactly match that article.
    if not topic or topic in excluded_topics or not valid_sources:
        historical_sources = {
            url.strip()
            for row in history
            for url in str(row.get("source_urls", "") or "").split()
            if url.strip().startswith(("https://", "http://"))
        }
        stop_words = {
            "the", "and", "for", "with", "your", "can", "could", "does",
            "help", "health", "healthy", "aging", "older", "adults", "after",
            "over", "under", "from", "that", "this", "what", "when", "why",
            "how", "their", "about", "into", "using", "new", "study"
        }

        def meaningful_tokens(value):
            return {
                token for token in normalize(value).split()
                if len(token) > 2 and token not in stop_words
            }

        def overlaps_excluded(candidate):
            tokens = meaningful_tokens(candidate)
            if not tokens:
                return True
            for prior in excluded_topics:
                prior_tokens = meaningful_tokens(prior)
                common = tokens & prior_tokens
                if len(common) >= 3 and len(common) / max(1, len(tokens | prior_tokens)) >= 0.60:
                    return True
            return False

        health_terms = {
            "heart", "blood", "pressure", "cancer", "brain", "memory", "sleep",
            "exercise", "muscle", "protein", "vitamin", "nutrition", "diet",
            "food", "kidney", "arthritis", "joint", "pain", "bone", "hearing",
            "vision", "diabetes", "glucose", "cholesterol", "infection",
            "virus", "vaccine", "immune", "nerve", "health", "disease",
            "aging", "mobility", "balance", "fall", "medication", "drug",
            "inflammation", "obesity", "walking", "fitness", "lung", "breathing"
        }
        administrative_terms = {
            "leadership", "appointed", "appointment", "named director",
            "new director", "chief executive", "ceo", "hospital corridor",
            "maternity overhaul", "political talks", "inquiry recommendations"
        }
        article_candidates = []
        for article in feed_items:
            if not article.get("url"):
                continue
            article_text = normalize(
                str(article.get("title", "")) + " " + str(article.get("summary", ""))
            )
            article_tokens = set(article_text.split())
            if not (article_tokens & health_terms):
                continue
            if any(term in article_text for term in administrative_terms):
                continue
            if overlaps_excluded(article.get("title", "")):
                continue
            article_candidates.append(article)
        article_candidates.sort(
            key=lambda article: article.get("url") in historical_sources
        )
        recovered = None
        for recovery_index, article in enumerate(article_candidates[:8], 1):
            prompt = (
                "Create ONE complete horizontal YouTube health video for American adults 50+ "
                "using ONLY the single research article below. This is a recovery from a rejected "
                "topic/source, so choose a clearly distinct, specific angle from the exclusions. "
                "Return JSON only with one object named long_video containing: topic,title,script,"
                "visual_terms,description,tags,source_urls. The script MUST be 600-750 spoken "
                "words. Include 12-18 ordered Pexels visual search phrases. Copy the exact article "
                "URL verbatim into source_urls. Do not use any other source and do not invent facts, "
                "statistics, diagnoses, cures, causal claims or medication advice. Include a natural "
                "subscribe invitation near the conclusion and the educational medical disclaimer.\\n\\n"
                "EXCLUDED TOPICS: " + json.dumps(sorted(excluded_topics), ensure_ascii=False)
                + "\\n\\nSINGLE VERIFIED ARTICLE:\\n"
                + json.dumps(article, ensure_ascii=False)
            )
            print(
                f"Targeted long-video recovery from one verified article "
                f"({recovery_index}/8): {article.get('title', '')}"
            )
            try:
                generated = parse_gemini_json(
                    gemini_text(prompt), f"targeted long video {recovery_index}"
                )
                candidate = generated.get("long_video", generated)
                candidate_topic = normalize(candidate.get("topic", "")) if isinstance(candidate, dict) else ""
                candidate_sources = candidate.get("source_urls") if isinstance(candidate, dict) else None
                if (
                    not candidate_topic
                    or overlaps_excluded(candidate_topic)
                    or not isinstance(candidate_sources, list)
                    or article["url"] not in candidate_sources
                    or not all(url in allowed_urls for url in candidate_sources)
                    or not all(candidate.get(key) for key in required)
                ):
                    print("Targeted long-video candidate failed topic, field or source validation.")
                    continue
                candidate["source_urls"] = [article["url"]]
                recovered = candidate
                break
            except Exception as exc:
                print(f"Targeted long-video recovery attempt failed safely: {exc}")

        if recovered is None:
            raise RuntimeError(
                "Could not generate a distinct long video with an exact verified source "
                "after eight article-targeted attempts. Nothing will be uploaded."
            )
        item = recovered
        topic = normalize(item.get("topic", ""))
        valid_sources = list(item["source_urls"])

    # Keep only exact allowlisted source URLs. Invented URLs are never accepted.
    item["source_urls"] = valid_sources
    sources = valid_sources

    words = len(re.findall(r"\b[\w\'-]+\b", item["script"]))
    if not 600 <= words <= 750:
        print(f"Long video script has {words} words; requesting Gemini expansion.")
        item = repair_long_video_script(item, feed_items, sources)
        words = len(re.findall(r"\b[\w'-]+\b", item["script"]))

    if not 600 <= words <= 750:
        raise RuntimeError(f"Long video script has {words} words; expected 600-750.")

    terms = item["visual_terms"]
    if isinstance(terms, str):
        terms = [term.strip() for term in terms.split(",") if term.strip()]
    if not isinstance(terms, list) or len(terms) < 8:
        raise RuntimeError("Long video must include at least 8 visual search phrases.")
    item["visual_terms"] = terms
    item.setdefault("thumbnail_text", "HEALTH AFTER 50")
    item.setdefault("pinned_comment", f"What question do you still have about {item['topic']}? Subscribe for more practical, evidence-based healthy-aging tips for adults 50+.")
    print(f"Validated long video: {item['title']} ({words} words)")
    return item


def repair_short_script(video, feed_items, valid_urls):
    """Regenerate an out-of-range Short script without changing its verified sources."""
    articles_by_url = {
        article["url"]: article
        for article in feed_items
        if article.get("url") in valid_urls
    }
    if not articles_by_url:
        raise RuntimeError(
            f"Cannot repair Short without a verified supplied source: {video.get('title', 'untitled')}"
        )

    original_script = video.get("script", "")
    for attempt in range(1, 6):
        prompt = (
            "Write or rewrite ONLY the spoken narration for this evidence-based YouTube Short. "
            "If no current script is supplied, create a complete original narration from the verified source articles. "
            "Return JSON only as an object with exactly one string field named script. "
            "The script must contain 70-95 whitespace-separated words (aim 78-90), suitable "
            "for a 30-45 second Short at a clear, unhurried pace. The first line must "
            "hook immediately with a recognizable problem or supported curiosity gap, "
            "then deliver a useful, evidence-backed payoff before the end. "
            "Use only facts supported by the supplied source article(s); do not invent "
            "statistics, diagnoses, cures, causal claims, or medication advice. "
            "Do not add or change sources.\n\n"
            "TITLE: " + video["title"] + "\n"
            "TOPIC: " + video["topic"] + "\n"
            "VERIFIED SOURCE ARTICLES:\n"
            + json.dumps(list(articles_by_url.values()), ensure_ascii=False)
            + "\n\nCURRENT SCRIPT:\n" + original_script
        )
        print(
            f"Repairing Short script ({attempt}/5): {video['title']}"
        )
        repaired = parse_gemini_json(
            gemini_text(prompt),
            f"Short script repair {attempt}"
        )
        candidate = repaired.get("script")
        if not isinstance(candidate, str) or not candidate.strip():
            print("Gemini script repair returned no usable script.")
            continue

        word_count = len(candidate.split())
        if 70 <= word_count <= 95:
            video["script"] = candidate.strip()
            video["source_urls"] = list(valid_urls)
            print(
                f"Short script repaired and validated: {word_count} words."
            )
            return video

        print(
            f"Repaired script still has {word_count} words; "
            "it will be retried."
        )

    raise RuntimeError(
        f"Gemini could not produce a 70-95 word Short after five repairs: "
        f"{video.get('title', 'untitled')}. Nothing will be uploaded."
    )


def validate_videos(result, feed_items, history, target_count=3):
    """Accept three unique, source-backed Shorts; ask Gemini for replacements when needed."""
    videos = result.get("videos", [])
    if not isinstance(videos, list):
        raise RuntimeError("The AI response does not contain a valid videos list.")

    allowed_urls = {item["url"] for item in feed_items}
    old_topics = {normalize(row.get("topic", "")) for row in history}
    old_titles = {normalize(row.get("title", "")) for row in history}

    accepted = []
    seen_topics = set()
    seen_titles = set()
    rejected_topics = set()
    rejected_titles = set()
    rejected_source_urls = set()

    def topic_is_near_duplicate(candidate):
        # Compare only against real prior publications and already accepted ideas.
        # Rejected Gemini drafts must not poison the comparison pool: otherwise
        # one bad batch can cause every later replacement to be rejected.
        stop_words = {
            "the", "and", "for", "with", "your", "can", "could", "does",
            "help", "health", "healthy", "aging", "older", "adults",
            "after", "over", "under", "from", "that", "this", "what",
            "when", "why", "how", "their", "about", "into", "using",
            "simple", "ways", "guide", "tips", "risk", "risks"
        }
        candidate_tokens = {
            token for token in normalize(candidate).split()
            if token not in stop_words and len(token) > 2
        }
        if not candidate_tokens:
            return False
        prior_values = old_topics | seen_topics
        for prior in prior_values:
            prior_tokens = {
                token for token in normalize(prior).split()
                if token not in stop_words and len(token) > 2
            }
            if not prior_tokens:
                continue
            common = candidate_tokens & prior_tokens
            # A single shared word (e.g. "heart" or "milk") is not enough
            # to make two health stories duplicates. Require a strong overall
            # similarity and at least three meaningful shared terms.
            union = candidate_tokens | prior_tokens
            if len(common) >= 3 and union and len(common) / len(union) >= 0.72:
                return True
        return False

    def inspect_candidates(candidates):
        for video in candidates:
            if len(accepted) >= target_count:
                break
            if not isinstance(video, dict):
                continue
            # Topic, title, narration and traceable sources are essential.
            # Metadata can be safely completed locally if Gemini omits it.
            # Topic is classification metadata, not narration or source evidence.
            # Derive it from the generated title if Gemini omits it, rather than
            # discarding an otherwise complete, source-backed Short.
            if not video.get("topic") and video.get("title"):
                video["topic"] = video["title"].strip()
                print(f"Derived missing topic from title: {video['title']}")

            # A fallback Gemini model may omit source_urls even when the script
            # was drafted from the supplied research. Recover citations in one
            # bounded metadata-only call; exact-URL allowlist validation remains
            # authoritative and rejects invented or unrelated sources.
            if (
                not video.get("source_urls")
                and video.get("title")
            ):
                # First recover the source deterministically from the exact
                # supplied feed. This avoids another model call when a weaker
                # fallback model omits source_urls in replacement objects.
                candidate_text = normalize(
                    str(video.get("title", "")) + " " + str(video.get("topic", ""))
                )
                candidate_tokens = {
                    token for token in re.findall(r"[a-z0-9]+", candidate_text)
                    if len(token) > 3
                }
                ranked_articles = []
                for article in feed_items:
                    article_text = normalize(
                        str(article.get("title", "")) + " "
                        + str(article.get("summary", "")) + " "
                        + str(article.get("content", ""))
                    )
                    article_tokens = {
                        token for token in re.findall(r"[a-z0-9]+", article_text)
                        if len(token) > 3
                    }
                    overlap = len(candidate_tokens & article_tokens)
                    if article.get("url") in allowed_urls and overlap >= 2:
                        ranked_articles.append((overlap, article["url"]))
                if ranked_articles:
                    ranked_articles.sort(key=lambda row: row[0], reverse=True)
                    best_score, best_url = ranked_articles[0]
                    video["source_urls"] = [best_url]
                    print(
                        f"Recovered exact source URL by title/article match "
                        f"(overlap {best_score}): {video['title']}"
                    )

            if (
                not video.get("source_urls")
                and video.get("title")
            ):
                source_prompt = (
                    'Select the exact source URL(s) from the supplied articles that directly '
                    'support this Short topic. Return JSON only: {"source_urls":[...]}. '
                    'Copy URLs verbatim; never invent URLs. If none directly supports it, '
                    'return an empty array. Do not invent facts.\\n\\n'
                    'TITLE: ' + str(video["title"]) + '\\nTOPIC: '
                    + str(video.get("topic", "")) + '\\nSCRIPT (may be missing): '
                    + str(video.get("script", "")) + '\\nARTICLES: '
                    + json.dumps(feed_items, ensure_ascii=False)
                )
                try:
                    source_result = parse_gemini_json(
                        gemini_text(source_prompt), "Short source metadata repair"
                    )
                    proposed_sources = source_result.get("source_urls")
                    if isinstance(proposed_sources, list):
                        video["source_urls"] = proposed_sources
                        print("Recovered Short source metadata; exact-URL validation will follow.")
                except Exception as exc:
                    print(f"Short source metadata repair failed: {exc}")

            # If Gemini returned a replacement idea without narration, create the
            # missing script from an exact allowlisted article before rejecting it.
            candidate_urls = video.get("source_urls", [])
            valid_candidate_urls = (
                [url for url in candidate_urls if url in allowed_urls]
                if isinstance(candidate_urls, list) else []
            )
            if (
                video.get("topic") and video.get("title")
                and not str(video.get("script", "")).strip()
                and valid_candidate_urls
            ):
                try:
                    video = repair_short_script(video, feed_items, valid_candidate_urls)
                except Exception as exc:
                    print(f"Missing Short narration could not be safely generated: {exc}")

            essential = ["topic", "title", "script", "source_urls"]
            missing = [key for key in essential if not video.get(key)]
            if missing:
                print(
                    "Rejected AI candidate; missing essential fields: "
                    + ", ".join(missing)
                )
                continue

            if not video.get("visual_terms"):
                video["visual_terms"] = [
                    f"{video['topic']} healthy aging",
                    f"{video['topic']} lifestyle",
                    "older adults everyday activities",
                    "healthy active lifestyle"
                ]
                print(f"Filled missing visual_terms locally: {video.get('title', 'untitled')}")

            if not video.get("description"):
                video["description"] = (
                    f"{video['title']}\\n\\n"
                    "This video is for educational purposes only and is not a substitute "
                    "for professional medical advice.\n\n"
                    "Subscribe for practical, evidence-based healthy-aging tips for adults 50+."
                )
                print(f"Filled missing description locally: {video.get('title', 'untitled')}")

            if not isinstance(video.get("tags"), list):
                video["tags"] = []
            video.setdefault("on_screen_hook", "DID YOU KNOW?")
            video.setdefault("pinned_comment", f"What do you think about {video['topic']}? Share your experience below — and subscribe for more practical health tips for adults 50+.")

            topic = normalize(video["topic"])
            title = normalize(video["title"])
            if not topic or not title:
                continue

            if topic in old_topics or topic in seen_topics or topic_is_near_duplicate(topic):
                print(f"Repeated or near-duplicate topic rejected: {topic}")
                rejected_topics.add(topic)
                candidate_sources = video.get("source_urls", [])
                if isinstance(candidate_sources, list):
                    rejected_source_urls.update(url for url in candidate_sources if url in allowed_urls)
                continue
            if title in old_titles or title in seen_titles:
                print(f"Repeated title rejected: {title}")
                rejected_titles.add(title)
                candidate_sources = video.get("source_urls", [])
                if isinstance(candidate_sources, list):
                    rejected_source_urls.update(url for url in candidate_sources if url in allowed_urls)
                continue

            source_urls = video["source_urls"]
            if not isinstance(source_urls, list):
                print(f"Rejected invalid source list: {title}")
                continue
            valid_urls = [url for url in source_urls if url in allowed_urls]
            if not valid_urls:
                print(f"Rejected without a supplied source: {title}")
                continue

            word_count = len(video["script"].split())
            if word_count < 70 or word_count > 95:
                print(f"Short script has {word_count} words; requesting a Gemini repair: {title}")
                video = repair_short_script(video, feed_items, valid_urls)
                word_count = len(video["script"].split())

            if word_count < 70 or word_count > 95:
                raise RuntimeError(
                    f"Short script remains outside 70-95 words after repair: {title}. Nothing will be uploaded."
                )

            video["source_urls"] = valid_urls
            accepted.append(video)
            seen_topics.add(topic)
            seen_titles.add(title)
            print(f"Accepted unique Short: {title} ({word_count} words)")

    inspect_candidates(videos)

    # Gemini sometimes ignores the exclusion list. Generate fresh replacements
    # instead of weakening duplicate-topic/title or source-verification rules.
    for attempt in range(1, 6):
        missing = target_count - len(accepted)
        if missing <= 0:
            break

        excluded = {
            "previous_topics": sorted(old_topics | seen_topics | rejected_topics),
            "previous_titles": sorted(old_titles | seen_titles | rejected_titles),
            "source_urls_previously_associated_with_rejected_ideas_are_not_forbidden": sorted(rejected_source_urls),
        }
        # Prevent Gemini from repeatedly selecting the same article/topic. If
        # enough unused research remains, replacements must come from it.
        # A source article may legitimately support several distinct angles.
        # Do not blacklist an entire article merely because one generated idea
        # based on it was a duplicate; source allowlisting and script validation
        # still protect factual traceability.
        replacement_articles = feed_items
        prompt = (
            "Create exactly " + str(missing) + " replacement YouTube Shorts in natural American English "
            "for adults 50+. These are replacements for rejected duplicate ideas. "
            "Every replacement must use a genuinely NEW topic and a NEW title not present in the exclusion lists. "
            "Choose high-interest 50+ stories: a recognizable concern plus a surprising source-backed insight, "
            "practical test, common mistake or overlooked habit and a clear payoff. Favor fresh angles "
            "adjacent to proven channel interest (muscle/B12, protein, heart/arteries, knee mobility, "
            "food additives, supplement/kidney safety and home mobility tests), but rotate domains and "
            "do not repeat the same subject cluster. Titles must be concise, specific, curiosity-led and "
            "mobile-readable; vary structures, avoid generic/academic phrasing, and never exaggerate, "
            "invent numbers or promise more than the source supports. Align title, opening hook and "
            "on-screen hook around one honest promise. "
            "Do not repeat or lightly rephrase excluded ideas, including semantic variants. "
            "A source article may support more than one genuinely distinct angle; avoid duplicating the same claim, "
            "not the URL itself. Choose a different health domain where the supplied research allows it, and do not "
            "make multiple videos about one nutrient, supplement, food, or identical study finding. "
            "Each spoken script must be 70-95 words (aim 78-90), designed for 30-45 seconds at a clear pace. Begin with a powerful first-second hook about a recognizable 50+ concern or a supported curiosity gap; no greeting or intro. Build curiosity, explain one clear evidence-backed point, deliver a useful payoff before the end, and close with a specific question. Never exaggerate, frighten or promise a cure. Add on_screen_hook (2-5 words) and pinned_comment (one specific question). "
            "Use only facts in the supplied articles and exact supplied source URLs. "
            "Do not invent statistics, diagnoses, cures, causal claims or medication advice. "
            "Every replacement MUST include a complete spoken narration in the script field; never return a title-only or metadata-only object. "
            "Required fields for EVERY Short: topic, title, script, visual_terms, description, tags, source_urls, on_screen_hook, pinned_comment. "
            "The script is mandatory plain narration of 70-95 words, not an outline, summary or empty string. "
            "source_urls must contain one or more exact URLs copied from the supplied articles that support the narration. "
            "Include 8-12 ordered Pexels visual search phrases, mixing relevant real-life footage, close-up details and simple medical illustration/diagram/motion-graphic searches when suitable stock assets exist; the educational medical disclaimer in each description, "
            "and a specific audience question in pinned_comment. Add a brief subscribe invitation to each "
            "description. In the spoken script, place the natural subscribe invitation around seconds "
            "10-15 (roughly 25-35 words in), after the hook and initial reason to care, not at the end. "
            "Return valid JSON only, with exactly this top-level shape: {\"videos\":[{\"topic\":\"...\",\"title\":\"...\",\"script\":\"70-95 spoken words...\",\"visual_terms\":[\"...\"],\"description\":\"...\",\"tags\":[\"...\"],\"source_urls\":[\"exact supplied URL\"],\"on_screen_hook\":\"2-5 words\",\"pinned_comment\":\"...?\"}]} . "
            "Do not omit any required field and do not return markdown fences.\n\n"
            "EXCLUSIONS:\n" + json.dumps(excluded, ensure_ascii=False)
            + "\n\nSUPPLIED SOURCE ARTICLES:\n"
            + json.dumps(replacement_articles, ensure_ascii=False)
        )
        print(f"Requesting {missing} unique replacement Short(s) from Gemini ({attempt}/5)...")
        generated_text = gemini_text(prompt)
        try:
            generated = parse_gemini_json(generated_text, f"replacement Shorts {attempt}")
        except RuntimeError:
            generated = repair_content_json(generated_text, feed_items, f"replacement Shorts {attempt}")

        replacement_videos = generated.get("videos", [])
        if not isinstance(replacement_videos, list) or not replacement_videos:
            print("Gemini returned no usable replacement Shorts.")
            continue

        before_count = len(accepted)
        inspect_candidates(replacement_videos)
        if len(accepted) == before_count:
            print("No new valid Shorts accepted in this replacement attempt.")

    # Last-resort, source-targeted recovery: Gemini often repeats a familiar
    # story when asked for several replacements at once. Generate one Short at
    # a time from a specific research article that has not appeared in channel
    # history. This increases topic diversity without weakening duplicate or
    # exact-source validation.
    if len(accepted) < target_count:
        historical_source_urls = set()
        for row in history:
            raw_sources = str(row.get("source_urls", "") or "")
            historical_source_urls.update(
                url.strip() for url in raw_sources.split()
                if url.strip().startswith(("https://", "http://"))
            )

        fresh_articles = []
        seen_article_urls = set()
        for article in feed_items:
            url = article.get("url", "")
            if not url or url in seen_article_urls:
                continue
            seen_article_urls.add(url)
            if url not in historical_source_urls and url not in rejected_source_urls:
                fresh_articles.append(article)

        # If today's feeds contain too few never-used URLs, allow previously
        # cited articles as a second tier, but still request a different angle.
        fallback_articles = [
            article for article in feed_items
            if article.get("url") and article.get("url") not in rejected_source_urls
        ]
        article_pool = fresh_articles + [
            article for article in fallback_articles
            if article.get("url") not in {item.get("url") for item in fresh_articles}
        ]

        for recovery_index, article in enumerate(article_pool[:8], 1):
            if len(accepted) >= target_count:
                break
            missing = target_count - len(accepted)
            focused_prompt = (
                "Create exactly ONE complete YouTube Short for American adults aged 50+ "
                "using ONLY the single research article supplied below. This is a targeted "
                "recovery because earlier batches repeated existing channel topics. "
                "Choose a specific, useful angle that is genuinely different from every "
                "excluded topic and title. Do not recycle a prior claim or merely rename it. "
                "Return JSON only with a top-level videos array containing exactly one object. "
                "Required fields: topic,title,script,visual_terms,description,tags,source_urls,"
                "on_screen_hook,pinned_comment. The narration must be 70-95 words, natural "
                "American English, start with a strong first-second hook, explain one "
                "evidence-backed point, give a useful takeaway and end with a specific question. "
                "Include a brief natural subscribe invitation around the middle. Use the exact "
                "article URL below in source_urls. Do not add facts, statistics, causal claims, "
                "diagnoses, cures or medical advice not supported by this article. "
                "Use 8-12 specific Pexels search phrases with visual variety. "
                "The topic must not be a semantic duplicate of the exclusions.\n\n"
                "EXCLUDED TOPICS AND TITLES:\n"
                + json.dumps({
                    "topics": sorted(old_topics | seen_topics | rejected_topics),
                    "titles": sorted(old_titles | seen_titles | rejected_titles),
                }, ensure_ascii=False)
                + "\n\nSINGLE ALLOWED ARTICLE:\n"
                + json.dumps(article, ensure_ascii=False)
            )
            print(
                f"Targeted recovery: requesting one Short from a "
                f"{'new' if article.get('url') not in historical_source_urls else 'previously cited'} "
                f"research article ({recovery_index}/8)..."
            )
            try:
                targeted = parse_gemini_json(
                    gemini_text(focused_prompt),
                    f"targeted replacement Short {recovery_index}",
                )
                candidates = targeted.get("videos", [])
                if isinstance(candidates, list):
                    inspect_candidates(candidates[:1])
                if len(accepted) < target_count:
                    print("Targeted article did not produce a new valid Short; moving to the next article.")
            except Exception as exc:
                print(f"Targeted replacement attempt {recovery_index} failed safely: {exc}")

    if len(accepted) != target_count:
        raise RuntimeError(
            f"Only {len(accepted)} of {target_count} requested valid unique Shorts passed "
            "after five batch attempts and up to eight article-targeted attempts. "
            "Duplicate and exact-source protections remain enabled. Nothing will be uploaded."
        )

    return accepted


# ============================================================
# GENERATE VIDEO WITH MONEYPRINTERTURBO
# ============================================================

def validate_mp4(path, expected_aspect):
    """Use ffprobe to reject corrupt, empty, or incorrectly oriented renders."""
    if not path.is_file() or path.stat().st_size < 1024:
        raise RuntimeError(f"Rendered MP4 is missing or unexpectedly small: {path}")

    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-show_entries", "stream=codec_type,width,height",
            "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    metadata = json.loads(probe.stdout)
    video_streams = [
        stream for stream in metadata.get("streams", [])
        if stream.get("codec_type") == "video"
    ]
    if not video_streams:
        raise RuntimeError(f"Rendered MP4 has no video stream: {path}")

    width = int(video_streams[0].get("width", 0))
    height = int(video_streams[0].get("height", 0))
    duration = float(metadata.get("format", {}).get("duration", 0))
    if width <= 0 or height <= 0 or duration <= 0:
        raise RuntimeError(f"Rendered MP4 has invalid dimensions or duration: {path}")

    ratio = width / height
    if expected_aspect == "9:16":
        if ratio >= 1:
            raise RuntimeError(f"Expected vertical 9:16 video, got {width}x{height}.")
        if duration > 180:
            raise RuntimeError(f"Short exceeds YouTube Shorts 3-minute limit: {duration:.1f}s.")
    elif expected_aspect == "16:9":
        if ratio <= 1.2:
            raise RuntimeError(f"Expected horizontal 16:9 video, got {width}x{height}.")
        if not 180 <= duration <= 480:
            raise RuntimeError(
                f"Horizontal video duration {duration:.1f}s is outside the 3-8 minute safety window."
            )
    else:
        raise RuntimeError(f"Unsupported expected aspect ratio: {expected_aspect}")

    print(
        f"MP4 validated: {path.name}, {width}x{height}, "
        f"{duration:.1f}s, aspect {expected_aspect}"
    )
    return True


def add_short_hook_overlay(video_path, hook):
    """Burn a brief, high-contrast opening hook into a Short without altering its audio."""
    hook = clean_text(hook)
    if not hook:
        print("No on-screen hook supplied; keeping the generated subtitles only.")
        return video_path

    hook_file = video_path.with_name(video_path.stem + ".hook.txt")
    output_path = video_path.with_name(video_path.stem + ".hooked.mp4")
    hook_file.write_text(hook[:48], encoding="utf-8")
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    drawtext = (
        f"drawtext=fontfile={font_path}:textfile='{hook_file.resolve().as_posix()}':"
        "fontcolor=white:fontsize=54:borderw=4:bordercolor=black:"
        "box=1:boxcolor=black@0.48:boxborderw=18:"
        "x=(w-text_w)/2:y=h*0.12:enable='between(t,0,2.8)'"
    )
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(video_path),
                "-vf", drawtext,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-c:a", "copy", "-movflags", "+faststart", str(output_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        output_path.replace(video_path)
        print(f"Opening hook overlay added: {hook}")
    except subprocess.CalledProcessError as exc:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(
            "Could not add the Short opening-hook overlay: "
            + (exc.stderr or str(exc))[-1200:]
        ) from exc
    finally:
        hook_file.unlink(missing_ok=True)

    return video_path


def render_video(item, index, aspect="9:16", label="Short"):

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    task_folder = VIDEO_DIR / "storage/tasks"
    task_folder.mkdir(parents=True, exist_ok=True)

    before = {
        path.resolve()
        for path in task_folder.rglob("*.mp4")
    }

    visual_terms = item["visual_terms"]
    if isinstance(visual_terms, list):
        visual_terms = ", ".join(str(term) for term in visual_terms if str(term).strip())
    elif not isinstance(visual_terms, str):
        raise RuntimeError(
            f"visual_terms must be a string or list of strings, got {type(visual_terms).__name__}"
        )

    command = [
        sys.executable,
        "cli.py",

        "--video-script",
        item["script"],

        "--video-terms",
        visual_terms,

        "--video-language",
        "en-US",

        "--video-source",
        "pexels",

        "--video-aspect",
        aspect,

        "--video-fit-mode",
        "cover",

        "--video-clip-duration",
        "3",

        "--video-concat-mode",
        "sequential",

        "--video-transition-mode",
        "fade-in",

        "--match-materials-to-script",

        "--voice-name",
        "en-US-ChristopherNeural",

        "--voice-rate",
        "0.92",

        "--subtitle-enabled",

        "--subtitle-position",
        "two_thirds_bottom",

        "--subtitle-display-mode",
        "word_by_word",

        "--subtitle-animation",
        "pop_spring",

        "--font-size",
        "68",

        "--text-fore-color",
        "#FFE45C",

        "--stroke-color",
        "#000000",

        "--stroke-width",
        "3",

        "--video-count",
        "1",

        "--bgm-type",
        "random",

        "--bgm-volume",
        "0.08",
    ]

    print(
        f"Generating {label} {index}: {item['title']}"
    )

    subprocess.run(
        command,
        cwd=VIDEO_DIR,
        check=True
    )

    candidates = [
        path
        for path in task_folder.rglob("*.mp4")
        if (
            path.is_file()
            and path.resolve() not in before
        )
    ]

    if not candidates:
        raise RuntimeError(
            "MoneyPrinterTurbo did not create a new MP4."
        )

    latest = max(
        candidates,
        key=lambda path: path.stat().st_mtime
    )

    safe_name = re.sub(
        r"[^a-z0-9]+",
        "-",
        item["title"].lower()
    ).strip("-")[:55]

    destination = UPLOAD_DIR / (
        f"{index:02d}-{safe_name}.mp4"
    )

    destination.write_bytes(latest.read_bytes())
    if aspect == "9:16":
        add_short_hook_overlay(destination, item.get("on_screen_hook", ""))

    validate_mp4(destination, aspect)

    print(f"Video file ready: {destination}")

    return destination


# ============================================================
# PENDING PUBLICATIONS
# ============================================================

def load_pending():
    """Load scripts waiting for YouTube upload."""

    if not PENDING_FILE.exists():
        return []

    try:
        data = json.loads(
            PENDING_FILE.read_text(encoding="utf-8")
        )

    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(
            f"Could not read pending publication file "
            f"{PENDING_FILE}: {exc}"
        ) from exc

    if not isinstance(data, list):
        raise RuntimeError(
            "Pending publication file must contain a JSON list."
        )

    return data


def save_pending(items):
    """Persist pending scripts atomically."""

    PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)

    temporary = PENDING_FILE.with_suffix(
        PENDING_FILE.suffix + ".tmp"
    )

    temporary.write_text(
        json.dumps(items, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    temporary.replace(PENDING_FILE)

    print(
        f"PENDING QUEUE SAVED: {len(items)} video(s) waiting."
    )


def is_upload_limit_error(exc):
    """Recognize YouTube's daily upload limit response."""

    details = str(exc)
    content = getattr(exc, "content", None)

    if content:
        if isinstance(content, bytes):
            details += " " + content.decode(
                "utf-8", errors="replace"
            )
        else:
            details += " " + str(content)

    return (
        "uploadLimitExceeded" in details
        or "number of videos they may upload" in details.lower()
    )


# ============================================================
# YOUTUBE
# ============================================================

def make_youtube_client():

    scopes = [
        "https://www.googleapis.com/auth/youtube.upload"
    ]

    credentials = Credentials(
        token=None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=scopes
    )

    credentials.refresh(Request())

    return build(
        "youtube",
        "v3",
        credentials=credentials,
        cache_discovery=False
    )


def upload_one(youtube, item, video_path):

    tags = item.get("tags", [])

    if not isinstance(tags, list):
        tags = []

    body = {
        "snippet": {
            "title": item["title"][:100],
            "description": item["description"][:5000],
            "tags": [
                str(tag)[:30]
                for tag in tags[:20]
            ],
            "categoryId": "26",
            "defaultLanguage": "en"
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False
        }
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        resumable=True
    )

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
        notifySubscribers=False
    )

    response = None
    consecutive_network_failures = 0

    while response is None:
        try:
            # Reuse the same resumable request after a transport interruption.
            # This lets YouTube report the committed byte range instead of
            # creating a second videos.insert request.
            status, response = request.next_chunk()
            consecutive_network_failures = 0
        except OSError as exc:
            consecutive_network_failures += 1
            if consecutive_network_failures > 3:
                print(
                    "YouTube upload transport failed after 3 retries: "
                    f"{exc}"
                )
                raise

            delay = min(5 * (2 ** (consecutive_network_failures - 1)), 20)
            print(
                "Transient network error during YouTube upload; "
                f"retrying the existing resumable session in {delay}s "
                f"(retry {consecutive_network_failures}/3): {exc}"
            )
            time.sleep(delay)
            continue

        if status:
            print(
                f"Uploading {item['title']}: "
                f"{int(status.progress() * 100)}%"
            )

    video_id = response["id"]
    video_url = f"https://www.youtube.com/watch?v={video_id}"

    print(f"SUCCESS: Published {item['title']}")
    print(f"YOUTUBE URL: {video_url}")

    return video_id, video_url


# ============================================================
# SAVE HISTORY AFTER EACH SUCCESSFUL UPLOAD
# ============================================================

def append_history(item, video_id, video_url):

    new_row = {
        "date_utc": dt.datetime.now(
            dt.timezone.utc
        ).isoformat(timespec="seconds"),

        "topic": item["topic"],
        "title": item["title"],
        "video_id": video_id,
        "video_url": video_url,

        "source_urls": " ".join(
            item["source_urls"]
        )
    }

    exists = (
        HISTORY.exists()
        and HISTORY.stat().st_size > 0
    )

    with HISTORY.open(
        "a",
        newline="",
        encoding="utf-8"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=HISTORY_FIELDS
        )

        if not exists:
            writer.writeheader()

        writer.writerow(new_row)

    print(f"HISTORY SAVED: {item['title']}")


# ============================================================
# MAIN PROGRAM
# ============================================================

def main():

    print("=" * 60)
    print("THE HEALTHY YEARS 404")
    print("DAILY RESEARCH - GEMINI - YOUTUBE SHORTS + LONG VIDEO")
    print("=" * 60)

    dry_run = os.getenv("DRY_RUN", "true").strip().lower() in {"1", "true", "yes"}
    require_env("GEMINI_API_KEY", "PEXELS_API_KEY")
    if not dry_run:
        require_env("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")

    print("DRY RUN ENABLED: videos will be rendered but NOT uploaded." if dry_run else "LIVE MODE: videos may be published publicly.")

    history = load_history()
    print(f"Loaded {len(history)} previous publications.")

    # One durable queue for every format. Legacy queue entries without a
    # format marker are treated as Shorts for backwards compatibility.
    pending = load_pending()
    videos = list(pending)
    retry_pending_only = (
        os.getenv("RETRY_PENDING_ONLY", "false").strip().lower()
        in {"1", "true", "yes"}
    )

    if retry_pending_only:
        if not videos:
            raise RuntimeError(
                "RETRY_PENDING_ONLY is enabled but the pending queue is empty."
            )
        print(
            "RETRY_PENDING_ONLY enabled: processing the existing queue "
            "without researching or generating additional videos."
        )
    else:
        # A pending horizontal video must never suppress the daily Shorts batch.
        # Top up the queue independently by format: keep pending items, add Shorts
        # until there are three, and add one horizontal video only if none is queued.
        pending_shorts = [
            item for item in videos
            if item.get("_video_format", "short") == "short"
        ]
        has_pending_long = any(
            item.get("_video_format", "short") == "long"
            for item in videos
        )

        if videos:
            print(f"Found {len(videos)} pending video(s); retrying them first.")
        if len(pending_shorts) < 3 or not has_pending_long:
            feed_items = get_research()
            result = call_openrouter(feed_items, history)

            missing_shorts = max(0, 3 - len(pending_shorts))
            if missing_shorts:
                print(
                    f"Queue contains {len(pending_shorts)} pending Short(s); "
                    f"generating {missing_shorts} additional Short(s)."
                )
                new_shorts = validate_videos(
                    result, feed_items, history, target_count=missing_shorts
                )
                for item in new_shorts:
                    queued = dict(item)
                    queued["_video_format"] = "short"
                    videos.append(queued)

            if not has_pending_long:
                print("No horizontal video is pending; generating one.")
                current_shorts = [
                    item for item in videos
                    if item.get("_video_format", "short") == "short"
                ]
                long_video = validate_long_video(
                    result, feed_items, history, current_shorts
                )
                queued_long = dict(long_video)
                queued_long["_video_format"] = "long"
                videos.append(queued_long)

    if len(videos) == 0:
        raise RuntimeError("No videos available to process.")

    # Publish the long-form video first so every Short can carry its direct URL.
    videos.sort(key=lambda item: 0 if item.get("_video_format", "short") == "long" else 1)
    save_pending(videos)
    youtube = None if dry_run else make_youtube_client()
    queued_videos = list(videos)
    long_video_url = None

    for index, item in enumerate(queued_videos, 1):
        video_format = item.get("_video_format", "short")
        is_long = video_format == "long"
        aspect = "16:9" if is_long else "9:16"
        label = "Long video" if is_long else "Short"

        print("")
        print(f"PROCESSING VIDEO {index}/{len(videos)} ({label})")

        try:
            video_path = render_video(
                item,
                index,
                aspect=aspect,
                label=label,
            )

            if dry_run:
                print(f"DRY RUN: rendered and validated, not uploaded: {video_path}")
                continue

            if not is_long and long_video_url:
                item["description"] = (
                    item.get("description", "").rstrip()
                    + "\n\nWatch the full explanation: " + long_video_url
                )[:5000]
                print(f"Added full-video link to Short description: {long_video_url}")
            video_id, video_url = upload_one(youtube, item, video_path)
            if is_long:
                long_video_url = video_url
                print(f"LONG VIDEO LINK FOR SHORTS: {long_video_url}")
            print("PINNED COMMENT TO ADD IN YOUTUBE STUDIO: " + str(item.get("pinned_comment", "")))
            if is_long:
                print("LONG VIDEO THUMBNAIL TEXT SUGGESTION: " + str(item.get("thumbnail_text", "")))
            append_history(item, video_id, video_url)

            # Remove each successful upload immediately; preserve all remaining
            # videos, including a horizontal video, if a later upload fails.
            save_pending(queued_videos[index:])

        except HttpError as exc:
            remaining = queued_videos[index - 1:]
            save_pending(remaining)

            if is_upload_limit_error(exc):
                print("\\nYOUTUBE DAILY UPLOAD LIMIT REACHED.")
                print(f"{len(remaining)} video(s) saved for the next run.")
                return

            print("YouTube upload failed; current and remaining videos were queued.")
            raise

        except Exception:
            save_pending(queued_videos[index - 1:])
            raise

    if dry_run:
        print("\\nDRY RUN COMPLETE: all queued videos were rendered and validated; none were uploaded.")
        print("The complete queue has been preserved for a later live run.")
    else:
        save_pending([])
        print("\\nALL QUEUED VIDEOS WERE UPLOADED AND RECORDED.")
    print("=" * 60)


# ============================================================
# START THE PROGRAM
# ============================================================

if __name__ == "__main__":
    main()