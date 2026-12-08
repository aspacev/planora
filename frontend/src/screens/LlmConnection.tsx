import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import {
  AI_CREDENTIAL_QUERY_KEY,
  AI_PROVIDERS_QUERY_KEY,
  checkCredential,
  listModels,
  readCredential,
  readProviders,
  saveCredential,
} from "../api/ai";
import type { LlmCredential, LlmModel, LlmProviderOption } from "../api/ai";
import { errorKey } from "../api/errors";
import { useToast } from "../components/toast";
import { useLocale } from "../i18n/LocaleProvider";

const CUSTOM = "custom";

/**
 * The LLM connection of the organization: which provider, which model, which key.
 *
 * The order of the fields is the order of the decisions: a provider is chosen, its key is typed,
 * and only then is there a list of models to choose from — the list is what that key can reach.
 *
 * The key is never handed out — only a "configured" flag. So an empty key field means "keep the
 * previous one", and that holds while the address stays the same: a key belongs to the provider
 * it was typed for, and another provider asks for its own.
 */
export function LlmConnection({ readOnly }: { readOnly: boolean }) {
  const credential = useQuery({
    queryKey: AI_CREDENTIAL_QUERY_KEY,
    queryFn: readCredential,
    retry: false,
  });
  const providers = useQuery({
    queryKey: AI_PROVIDERS_QUERY_KEY,
    queryFn: readProviders,
    retry: false,
  });

  // A 403 refusal here is not a breakage: a non-owner simply does not see this block.
  if (!credential.data || !providers.data) return null;
  // The form's state starts from the saved connection, so it is mounted once that is known —
  // rather than mounted empty and then synchronized with what arrives.
  return <LlmForm saved={credential.data} providers={providers.data} readOnly={readOnly} />;
}

function LlmForm({
  saved,
  providers,
  readOnly,
}: {
  saved: LlmCredential;
  providers: LlmProviderOption[];
  readOnly: boolean;
}) {
  const { t } = useLocale();
  const queryClient = useQueryClient();
  const showToast = useToast();
  const known = providers.some((option) => option.id === saved.provider);
  const [provider, setProvider] = useState(known ? saved.provider : (providers[0]?.id ?? CUSTOM));
  const [baseUrl, setBaseUrl] = useState(saved.provider === CUSTOM ? saved.base_url : "");
  const [model, setModel] = useState(saved.model);
  const [key, setKey] = useState("");
  const [models, setModels] = useState<LlmModel[] | null>(null);

  const custom = provider === CUSTOM;
  const connection = { provider, base_url: custom ? baseUrl.trim() : "", api_key: key.trim() };
  // The stored key applies only to the address it was typed for — the server holds the same rule.
  const sameAddress =
    saved.configured &&
    provider === saved.provider &&
    (!custom || baseUrl.trim().replace(/\/+$/, "") === saved.base_url);
  const hasKey = key.trim() !== "" || sameAddress;
  const unchanged = sameAddress && key.trim() === "" && model.trim() === saved.model;

  const save = useMutation({
    mutationFn: saveCredential,
    onSuccess: (result) => {
      queryClient.setQueryData(AI_CREDENTIAL_QUERY_KEY, result);
      setKey("");
      check.reset();
      // The key field is cleared on success — and without a toast this clearing reads as "the input
      // was not accepted", exactly the opposite of what it means.
      showToast({ message: t("common.saved") });
    },
  });
  const load = useMutation({ mutationFn: listModels, onSuccess: setModels });
  const check = useMutation({ mutationFn: checkCredential });

  // What was asked of one provider says nothing about another.
  function forget() {
    setModels(null);
    load.reset();
    save.reset();
    check.reset();
  }

  const error = save.error ?? load.error ?? check.error;

  return (
    <form
      className="settings__fieldset"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate({ ...connection, model: model.trim() });
      }}
    >
      <h2>{t("settings.llm.title")}</h2>
      <p className="muted">{t("settings.llm.hint")}</p>

      <p className="field">
        <label htmlFor="llm-provider">{t("settings.llm.provider")}</label>
        <select
          id="llm-provider"
          name="llm-provider"
          value={provider}
          disabled={readOnly}
          onChange={(event) => {
            setProvider(event.target.value);
            // A model's name means something only at its own provider.
            setModel(event.target.value === saved.provider ? saved.model : "");
            forget();
          }}
        >
          {providers.map((option) => (
            <option key={option.id} value={option.id}>
              {option.name || t("settings.llm.custom")}
            </option>
          ))}
        </select>
      </p>

      {custom && (
        <p className="field">
          <label htmlFor="llm-base-url">{t("settings.llm.base_url")}</label>
          <span className="muted">{t("settings.llm.base_url_hint")}</span>
          <input
            id="llm-base-url"
            name="llm-base-url"
            value={baseUrl}
            disabled={readOnly}
            onChange={(event) => {
              setBaseUrl(event.target.value);
              forget();
            }}
          />
        </p>
      )}

      <p className="field">
        <label htmlFor="llm-key">{t("settings.llm.key")}</label>
        <span className="muted">
          {sameAddress
            ? t("settings.llm.key_set")
            : saved.configured
              ? t("settings.llm.key_other")
              : t("settings.llm.key_missing")}
        </span>
        <input
          id="llm-key"
          name="llm-key"
          type="password"
          autoComplete="off"
          value={key}
          disabled={readOnly}
          onChange={(event) => setKey(event.target.value)}
        />
      </p>

      <p className="field">
        <label htmlFor="llm-model">{t("settings.llm.model")}</label>
        <span className="muted">
          {models === null
            ? t("settings.llm.model_hint")
            : t("settings.llm.models_loaded", { count: models.length })}
        </span>
        {/* A field with suggestions rather than a closed list: an aggregator has hundreds of
            models, so the list has to be searchable by typing, and a local server may have no
            list at all — the name is then typed as it is. */}
        <input
          id="llm-model"
          name="llm-model"
          list="llm-models"
          autoComplete="off"
          value={model}
          disabled={readOnly}
          onChange={(event) => setModel(event.target.value)}
        />
        <datalist id="llm-models">
          {(models ?? []).map((option) => (
            <option key={option.id} value={option.id}>
              {option.name}
            </option>
          ))}
        </datalist>
      </p>

      {error !== null && (
        <p className="error" role="alert">
          {t(errorKey(error))}
        </p>
      )}
      {check.isSuccess && (
        <p className="muted" role="status">
          {t("settings.llm.check_ok")}
        </p>
      )}

      <p className="settings__actions">
        <button
          type="button"
          className="button--ghost"
          disabled={readOnly || !hasKey || load.isPending}
          onClick={() => {
            save.reset();
            check.reset();
            load.mutate(connection);
          }}
        >
          {t(load.isPending ? "settings.llm.models_loading" : "settings.llm.models_load")}
        </button>
        <button type="submit" disabled={readOnly || !hasKey || !model.trim() || save.isPending}>
          {t("settings.llm.save")}
        </button>
        {/* The check is of the saved connection: it makes a real request with the stored key, so
            it waits until the form holds nothing unsaved. */}
        <button
          type="button"
          className="button--ghost"
          disabled={readOnly || !unchanged || check.isPending}
          onClick={() => {
            save.reset();
            load.reset();
            check.mutate();
          }}
        >
          {t(check.isPending ? "settings.llm.checking" : "settings.llm.check")}
        </button>
      </p>
    </form>
  );
}
