import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { beforeEach, describe, expect, it } from "vitest";

import { server } from "../test/server";
import { ORG, renderApp, sessionHandlers } from "../test/utils";

const PROVIDERS = [
  { id: "openrouter", name: "OpenRouter", base_url: "https://openrouter.ai/api/v1" },
  { id: "openai", name: "OpenAI", base_url: "https://api.openai.com/v1" },
  { id: "custom", name: "", base_url: null },
];

const NOT_CONFIGURED = { provider: "", base_url: "", model: "", configured: false };
const SAVED = {
  provider: "openrouter",
  base_url: "https://openrouter.ai/api/v1",
  model: "openai/gpt-4o-mini",
  configured: true,
};

type Body = Record<string, unknown>;

/** The organization screen with the connection block; returns what the block sent. */
function llmFixtures(credential: Body = NOT_CONFIGURED, role = "owner") {
  const sent: { saved: Body[]; listed: Body[]; checks: number } = {
    saved: [],
    listed: [],
    checks: 0,
  };
  server.use(
    http.get("/api/org", () => HttpResponse.json({ ...ORG, role })),
    http.get("/api/ai/credential", () => HttpResponse.json(credential)),
    http.get("/api/ai/providers", () => HttpResponse.json(PROVIDERS)),
    http.post("/api/ai/models", async ({ request }) => {
      sent.listed.push((await request.json()) as Body);
      return HttpResponse.json([
        { id: "anthropic/claude-sonnet", name: "Claude Sonnet" },
        { id: "openai/gpt-4o-mini", name: "GPT-4o mini" },
      ]);
    }),
    http.put("/api/ai/credential", async ({ request }) => {
      const body = (await request.json()) as Body;
      sent.saved.push(body);
      return HttpResponse.json({
        provider: body.provider,
        base_url: body.base_url || "https://openrouter.ai/api/v1",
        model: body.model,
        configured: true,
      });
    }),
    http.post("/api/ai/credential/check", () => {
      sent.checks += 1;
      return HttpResponse.json({ ok: true });
    }),
  );
  return sent;
}

describe("подключение LLM", () => {
  beforeEach(() => {
    server.use(...sessionHandlers());
  });

  it("провайдер, ключ, список моделей, модель — и подключение сохранено", async () => {
    const sent = llmFixtures();
    renderApp({ route: "/settings/organization" });

    const provider = await screen.findByLabelText("Провайдер");
    // The first provider of the catalogue is offered, and its address is not asked for.
    expect(provider).toHaveValue("openrouter");
    expect(screen.queryByLabelText("Адрес (base URL)")).not.toBeInTheDocument();
    // Without a key there is nothing to ask the provider with.
    expect(screen.getByRole("button", { name: "Загрузить модели" })).toBeDisabled();

    await userEvent.type(screen.getByLabelText("Ключ"), "sk-or-123");
    await userEvent.click(screen.getByRole("button", { name: "Загрузить модели" }));

    expect(await screen.findByText(/Найдено моделей: 2/)).toBeInTheDocument();
    expect(sent.listed).toEqual([{ provider: "openrouter", base_url: "", api_key: "sk-or-123" }]);
    expect(document.querySelectorAll("#llm-models option")).toHaveLength(2);

    await userEvent.type(screen.getByLabelText("Модель"), "anthropic/claude-sonnet");
    await userEvent.click(screen.getByRole("button", { name: "Сохранить подключение" }));

    await waitFor(() =>
      expect(sent.saved).toEqual([
        {
          provider: "openrouter",
          base_url: "",
          api_key: "sk-or-123",
          model: "anthropic/claude-sonnet",
        },
      ]),
    );
    // The key leaves the field once it is stored.
    await waitFor(() => expect(screen.getByLabelText("Ключ")).toHaveValue(""));
    expect(screen.getByText(/Ключ задан/)).toBeInTheDocument();
  });

  it("сохранённое подключение проверяется настоящим запросом", async () => {
    const sent = llmFixtures(SAVED);
    renderApp({ route: "/settings/organization" });

    expect(await screen.findByLabelText("Модель")).toHaveValue("openai/gpt-4o-mini");
    await userEvent.click(screen.getByRole("button", { name: "Проверить подключение" }));

    expect(await screen.findByRole("status")).toHaveTextContent("Подключение работает");
    expect(sent.checks).toBe(1);
  });

  it("отказ провайдера при проверке объяснён словами", async () => {
    llmFixtures(SAVED);
    server.use(
      http.post("/api/ai/credential/check", () =>
        HttpResponse.json({ detail: "llm_key_rejected" }, { status: 502 }),
      ),
    );
    renderApp({ route: "/settings/organization" });

    await userEvent.click(await screen.findByRole("button", { name: "Проверить подключение" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Провайдер не принял ключ");
  });

  it("другой провайдер просит свой ключ и не проверяется, пока не сохранён", async () => {
    llmFixtures(SAVED);
    renderApp({ route: "/settings/organization" });

    await userEvent.selectOptions(await screen.findByLabelText("Провайдер"), "openai");

    expect(screen.getByText(/Сохранённый ключ — от другого провайдера/)).toBeInTheDocument();
    // A model of one provider means nothing at another.
    expect(screen.getByLabelText("Модель")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Загрузить модели" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Сохранить подключение" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Проверить подключение" })).toBeDisabled();

    // Back to the saved provider — and its model with it.
    await userEvent.selectOptions(screen.getByLabelText("Провайдер"), "openrouter");
    expect(screen.getByLabelText("Модель")).toHaveValue("openai/gpt-4o-mini");
    expect(screen.getByRole("button", { name: "Проверить подключение" })).toBeEnabled();
  });

  it("свой адрес вводится только у «другого» провайдера, а без списка модель вписывается руками", async () => {
    const sent = llmFixtures();
    server.use(
      http.post("/api/ai/models", () =>
        HttpResponse.json({ detail: "llm_models_unavailable" }, { status: 502 }),
      ),
    );
    renderApp({ route: "/settings/organization" });

    await userEvent.selectOptions(await screen.findByLabelText("Провайдер"), "custom");
    await userEvent.type(screen.getByLabelText("Адрес (base URL)"), "https://llm.example.com/v1");
    await userEvent.type(screen.getByLabelText("Ключ"), "k");
    await userEvent.click(screen.getByRole("button", { name: "Загрузить модели" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("нет списка моделей");

    await userEvent.type(screen.getByLabelText("Модель"), "llama-3");
    await userEvent.click(screen.getByRole("button", { name: "Сохранить подключение" }));

    await waitFor(() =>
      expect(sent.saved).toEqual([
        {
          provider: "custom",
          base_url: "https://llm.example.com/v1",
          api_key: "k",
          model: "llama-3",
        },
      ]),
    );
  });
});
