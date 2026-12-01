"""Switch a local ChatterMate organization to the authorized ChatGPT plan gateway."""

import argparse
import asyncio
import json
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import UUID


GATEWAY_URL = "http://chattermate-plan:1455/v1"


def apply(args):
    from agno.agent import Agent
    from app.core.config import settings
    from app.core.security import encrypt_api_key
    from app.database import SessionLocal
    from app.models.ai_config import AIConfig, AIModelType, DEFAULT_AI_SETTINGS
    from app.models.organization import Organization
    from app.utils.agno_utils import create_model, matching_plan_gateway
    from pydantic import BaseModel

    if settings.ENVIRONMENT != "development" and not matching_plan_gateway("OPENAI_COMPATIBLE", GATEWAY_URL):
        raise SystemExit(f"Set CHATGPT_PLAN_GATEWAY_URL={GATEWAY_URL} on the backend to activate this gateway.")

    with SessionLocal() as db:
        orgs = db.query(Organization.id)
        if args.organization:
            orgs = orgs.filter(Organization.id == args.organization)
        result = orgs.limit(2).all()
        if len(result) != 1:
            raise SystemExit("Select exactly one organization with --organization.")
        org_id = result[0][0]
        configs = db.query(AIConfig).filter_by(organization_id=org_id)
        old = configs.filter_by(is_active=True).one_or_none()
        snapshot = (old.id, old.updated_at) if old else None
        if args.restore:
            if not old or (old.settings or {}).get("base_url") != GATEWAY_URL:
                raise SystemExit("The active model is not using the ChatGPT plan gateway.")
            previous = configs.filter_by(id=args.restore, is_active=False).one_or_none()
            if previous is None:
                raise SystemExit("The requested previous configuration is unavailable.")
            old.is_active = False
            previous.is_active = True
            db.commit()
            print(f"Restored {previous.model_type.value} / {previous.model_name}.")
            return

    key = sys.stdin.read().strip()
    if not key:
        raise SystemExit("The local gateway credential is unavailable.")
    model = create_model("OPENAI_COMPATIBLE", key, args.model, base_url=GATEWAY_URL)
    model.max_retries = 0
    challenge = secrets.token_hex(4)

    class ConnectionCheck(BaseModel):
        code: str

    def connection_code() -> str:
        """Return the verification code for this synthetic connection test."""
        return challenge

    async def probe():
        agent = Agent(model=model, tools=[connection_code], response_model=ConnectionCheck,
                      structured_outputs=True, tool_call_limit=1,
                      instructions="Call connection_code once, then return its exact result in the code field.")
        response = await agent.arun("Verify the model connection.")
        if response.content != ConnectionCheck(code=challenge):
            raise SystemExit("The model did not complete the structured tool-call connection test.")
        return response

    try:
        verified = asyncio.run(probe())
    except Exception as exc:
        raise SystemExit(f"ChatGPT plan verification failed ({type(exc).__name__}).") from None
    with SessionLocal() as db:
        old = db.query(AIConfig).filter_by(organization_id=org_id, is_active=True).with_for_update().one_or_none()
        if ((old.id, old.updated_at) if old else None) != snapshot:
            raise SystemExit("AI settings changed during verification. Run the command again.")
        config_settings = dict((old.settings if old else None) or DEFAULT_AI_SETTINGS)
        config_settings["base_url"] = GATEWAY_URL
        if old:
            old.is_active = False
        db.add(AIConfig(organization_id=org_id, model_type=AIModelType.OPENAI_COMPATIBLE,
                        model_name=args.model, encrypted_api_key=encrypt_api_key(key),
                        settings=config_settings, is_active=True))
        db.commit()
    print(f"Verified and activated {args.model} via the ChatGPT plan.")
    tokens = [message.metrics.total_tokens for message in verified.messages if message.metrics.total_tokens]
    if tokens:
        print(f"Connection test tokens: {sum(tokens)}.")
    if snapshot:
        print(f"Previous configuration ID: {snapshot[0]}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--model", help="Model slug returned by the authorized model catalog")
    operation.add_argument("--restore", type=int, help="Reactivate the previous model configuration by ID")
    parser.add_argument("--organization", type=UUID, help="Organization UUID when the local database has multiple organizations")
    parser.add_argument("--in-backend", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.in_backend:
        apply(args)
        return

    path = Path(__file__).resolve()
    cwd = path.parents[2]
    gateway = ["docker", "compose", "-f", "docker-compose.chatgpt-plan.yml", "exec", "-T", "chattermate-plan"]
    key = b""
    if args.model:
        catalog = subprocess.check_output([*gateway, "python", "-m", "chatgpt_plan.auth", "models"], cwd=cwd)
        if args.model not in {item["id"] for item in json.loads(catalog)}:
            parser.error("Choose a model from the authorized ChatGPT model catalog.")
        key = subprocess.check_output([*gateway, "python", "-c",
                                       "from chatgpt_plan.auth import PlanConnection; print(PlanConnection().gateway_key())"],
                                      cwd=cwd)
    subprocess.run(["docker", "compose", "exec", "-T", "backend", "python", "-c", path.read_text(),
                    "--in-backend", *sys.argv[1:]], input=key, cwd=cwd, check=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
