from fastapi import FastAPI, Request, Header, HTTPException, Depends, BackgroundTasks
from fastapi.responses import RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
import hmac
import hashlib
import json
import os
import logging
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv

from core.database import SessionLocal, PullRequest, Review, Metric, init_db
from core.llm_engine import LLMEngine
from core.github_client import GitHubClient

load_dotenv()
logger = logging.getLogger(__name__)

app = FastAPI(title="CodeReview AI - Webhook Listener")

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:5000").split(","),
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Hub-Signature-256", "X-GitHub-Event"],
)


@app.get("/")
def root():
    dashboard_url = os.getenv("DASHBOARD_URL", "/docs")
    return RedirectResponse(url=dashboard_url, status_code=307)


@app.get("/health")
def health():
    return {"status": "healthy"}


GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
llm_engine = LLMEngine(provider=os.getenv("LLM_PROVIDER", "openai"))
_scan_executor = ThreadPoolExecutor(max_workers=2)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def verify_signature(payload: bytes, signature: str) -> bool:
    """Validate GitHub's SHA-256 webhook signature without leaking timing information."""
    if not GITHUB_WEBHOOK_SECRET or not signature:
        return False
    try:
        algorithm, supplied_digest = signature.split("=", 1)
    except ValueError:
        return False
    if algorithm.lower() != "sha256" or len(supplied_digest) != 64:
        return False
    expected = hmac.new(
        GITHUB_WEBHOOK_SECRET.encode("utf-8"),
        msg=payload,
        digestmod=hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, supplied_digest.lower())


@app.on_event("startup")
def startup_event():
    init_db()


@app.post("/webhook")
async def github_webhook(
    request: Request,
    x_hub_signature_256: str = Header(default=""),
    db: Session = Depends(get_db),
):
    payload = await request.body()
    if not verify_signature(payload, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        event_data = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event_type = request.headers.get("X-GitHub-Event")
    if event_type != "pull_request":
        return {"status": "ignored"}

    action = event_data.get("action")
    if action not in {"opened", "reopened", "synchronize"}:
        return {"status": "ignored"}

    pr_data = event_data.get("pull_request")
    repo_data = event_data.get("repository")
    if not isinstance(pr_data, dict) or not isinstance(repo_data, dict):
        raise HTTPException(status_code=400, detail="Missing pull_request or repository data")

    try:
        repo_full_name = repo_data["full_name"]
        pr_number = int(pr_data["number"])
        github_id = int(pr_data["id"])
        diff_url = pr_data["diff_url"]
        title = pr_data["title"]
        author = pr_data["user"]["login"]
        state = pr_data["state"]
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Malformed pull request data")

    pr = db.query(PullRequest).filter(PullRequest.github_id == github_id).first()
    if not pr:
        pr = PullRequest(
            github_id=github_id,
            repo_name=repo_full_name,
            pr_number=pr_number,
            title=title,
            author=author,
            state=state,
        )
        db.add(pr)
    else:
        pr.repo_name = repo_full_name
        pr.pr_number = pr_number
        pr.title = title
        pr.author = author
        pr.state = state
    db.commit()
    db.refresh(pr)

    import requests
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}"} if GITHUB_TOKEN else {}
    mock_diff = event_data.get("mock_diff")
    try:
        if mock_diff is not None:
            diff_text = str(mock_diff)
        else:
            response = requests.get(diff_url, headers=headers, timeout=(5, 20))
            response.raise_for_status()
            diff_text = response.text
    except requests.RequestException:
        logger.exception("Failed to fetch diff for %s#%s", repo_full_name, pr_number)
        raise HTTPException(status_code=502, detail="Failed to fetch pull request diff")

    try:
        feedback = llm_engine.analyze_diff(diff_text)
    except Exception:
        logger.exception("Review analysis failed for %s#%s", repo_full_name, pr_number)
        raise HTTPException(status_code=502, detail="Review analysis failed")

    review = Review(pr_id=pr.id, review_status="completed", feedback=feedback)
    db.add(review)
    bug_count = sum(
        1 for item in feedback
        if isinstance(item, dict) and item.get("severity") in {"MEDIUM", "CRITICAL"}
    )
    critical_count = sum(
        1 for item in feedback
        if isinstance(item, dict) and item.get("severity") == "CRITICAL"
    )
    db.add(Metric(
        repo_name=repo_full_name,
        bug_count=bug_count,
        critical_count=critical_count,
        avg_review_time=30,
    ))
    db.commit()
    db.refresh(review)

    if GITHUB_TOKEN:
        comment_url = f"https://api.github.com/repos/{repo_full_name}/issues/{pr_number}/comments"
        comment_lines = ["### CodeReview AI Feedback", ""]
        for item in feedback:
            if not isinstance(item, dict):
                continue
            severity = str(item.get("severity", "LOW"))
            comment = str(item.get("comment", ""))
            suggestion = str(item.get("fix_suggestion", ""))
            comment_lines.append(f"- **{severity}**: {comment}")
            if suggestion:
                comment_lines.append(f"  - Suggestion: {suggestion}")
        try:
            response = requests.post(
                comment_url,
                headers={**headers, "Accept": "application/vnd.github+json"},
                json={"body": "\n".join(comment_lines)},
                timeout=(5, 15),
            )
            response.raise_for_status()
        except requests.RequestException:
            logger.exception("Failed to post review comment for %s#%s", repo_full_name, pr_number)

    return {"status": "success", "review_id": review.id}


def perform_bulk_scan(token: str):
    """Run a bulk scan with an independent database session owned by this worker."""
    client = GitHubClient(token)
    db = SessionLocal()
    try:
        repos = client.list_repositories()
        for repo in repos:
            owner = repo["owner"]["login"]
            repo_name = repo["name"]
            full_name = repo["full_name"]
            pr_title = f"Bulk Scan: {repo_name}"
            pr = db.query(PullRequest).filter(
                PullRequest.repo_name == full_name,
                PullRequest.title == pr_title,
            ).first()
            if not pr:
                pr = PullRequest(
                    github_id=None,
                    repo_name=full_name,
                    pr_number=0,
                    title=pr_title,
                    author=owner,
                    state="completed",
                )
                db.add(pr)
                db.commit()
                db.refresh(pr)

            contents = client.get_repo_contents(owner, repo_name)
            all_feedback = []
            for item in contents:
                if item.get("type") == "file" and item.get("name", "").endswith((".py", ".js", ".ts")):
                    content = client.get_file_content(owner, repo_name, item["path"])
                    if content:
                        all_feedback.extend(llm_engine.analyze_code(content, item["name"]))

            if all_feedback:
                db.add(Review(pr_id=pr.id, review_status="completed", feedback=all_feedback))
                bug_count = sum(
                    1 for item in all_feedback
                    if isinstance(item, dict) and item.get("severity") in {"MEDIUM", "CRITICAL"}
                )
                critical_count = sum(
                    1 for item in all_feedback
                    if isinstance(item, dict) and item.get("severity") == "CRITICAL"
                )
                db.add(Metric(
                    repo_name=full_name,
                    bug_count=bug_count,
                    critical_count=critical_count,
                    avg_review_time=60,
                ))
                db.commit()
    except Exception:
        db.rollback()
        logger.exception("Bulk scan failed")
        raise
    finally:
        db.close()


@app.post("/api/bulk-scan")
async def start_bulk_scan(request: Request, background_tasks: BackgroundTasks):
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    token = body.get("token") if isinstance(body, dict) else None
    if not token:
        raise HTTPException(status_code=400, detail="Token required")
    # Use a background worker that creates and closes its own DB session.
    background_tasks.add_task(perform_bulk_scan, token)
    return {"status": "started", "message": "Bulk scan initiated in background"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
