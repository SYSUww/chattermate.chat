# ChatGPT plan usage in local ChatterMate

The local Docker stack can use the same ChatGPT account you use for Codex. Authorize ChatterMate separately through OpenAI's **Continue with ChatGPT** flow. ChatterMate uses that authorization for eligible Responses API calls. OpenAI shows the app's usage and limits in [ChatGPT Settings → Usage](https://chatgpt.com/settings/usage).

## Connect and activate

Start the local ChatterMate stack first, then run the following from the repository root.

```sh
backend_container=$(docker compose ps -q backend)
export CHATTERMATE_DEV_BACKEND_IMAGE="$(docker inspect --format '{{.Config.Image}}' "$backend_container")"
export CHATTERMATE_DEV_NETWORK="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}_app-network' "$backend_container")"
docker compose -f docker-compose.chatgpt-plan.yml up -d
docker compose -f docker-compose.chatgpt-plan.yml exec -T chattermate-plan python -m chatgpt_plan.auth connect
```

Open the printed one-time link on the same computer and select **Continue with ChatGPT**. You have 10 minutes on OpenAI to select the intended account and workspace and grant plan usage to ChatterMate. The browser returns to `127.0.0.1:1455` when authorization completes.

```sh
docker compose -f docker-compose.chatgpt-plan.yml exec -T chattermate-plan python -m chatgpt_plan.auth models
python3 backend/chatgpt_plan/configure.py --model YOUR_MODEL_SLUG
```

Choose a slug from the account's model list. Activation verifies a synthetic tool call and a structured reply using the selected model. This test uses ChatGPT plan quota. A successful test switches the organization to the **OpenAI-compatible** provider at `http://chattermate-plan:1455/v1` and prints the previous configuration ID. Pass `--organization` with the organization UUID if the local database has more than one organization.

The separate Compose file defaults to the `chattermate_app-network` network and the `chattermate-backend` image. If your Compose file gives the backend an explicit network name, set `CHATTERMATE_DEV_NETWORK` to that name. The gateway publishes its callback port on loopback and requires a separate local credential for inference. It stores OAuth credentials in its private Docker volume. The app database stores the encrypted local gateway credential.

## Usage and recovery

The organization uses the selected ChatGPT plan for replies and background tasks that read its AI configuration. The gateway forwards token counts when OpenAI returns them. Quota or authorization failures surface as model errors. The existing provider can be restored using its saved configuration ID.

```sh
python3 backend/chatgpt_plan/configure.py --restore PREVIOUS_CONFIG_ID
docker compose -f docker-compose.chatgpt-plan.yml exec -T chattermate-plan python -m chatgpt_plan.auth disconnect
docker compose -f docker-compose.chatgpt-plan.yml down
```

Run `connect` again to renew an expired authorization. Use the `disconnect` command when you want to clear the session or switch ChatGPT accounts. The Docker volume persists across restarts. If remote revocation cannot be confirmed, remove the app's access in ChatGPT Settings.

The plan preview requires a streamed upstream request. The gateway waits for upstream completion before handing a reply or tool call to ChatterMate. The preview does not accept a per-request output token cap. Model and workspace availability are subject to the connected account. This setup targets local development. OpenAI has a separate [interest form](https://openai.com/form/sign-in-with-chatgpt-interest/) for paid or remotely hosted apps.

See OpenAI's [Sign in with ChatGPT documentation](https://developers.openai.com/siwc/token-sharing-open-source) for authorization, usage and supported request options.
