import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  confirmPasswordReset,
  confirmPrivacyAccessCode,
  confirmPrivacyErasure,
  confirmSetPassword,
  confirmWebRegistrationEmail,
  createDeletionPrivacyRequest,
  createWebRegistrationIntent,
  deleteLineageDeclaration,
  deleteWebParticipantSession,
  getExistingAccount,
  getLineageDeclaration,
  getWebParticipantSession,
  getMyRegistrations,
  getWebEventRegistrationForm,
  getWebEventCatalog,
  getWebRegistrationIntentStatus,
  isSafePublicUrl,
  PublicApiError,
  loginExistingAccount,
  issueWebParticipantSession,
  logoutExistingAccount,
  putLineageDeclaration,
  requestSetPassword,
  requestPasswordReset,
  requestPrivacyAccessCode,
  resendWebRegistrationCode,
} from "./api";
import {
  EVENT_ID,
  OCCURRENCE_ONE_ID,
  eventResponse,
  myRegistration,
  responseWithOccurrences,
  responseWithQuestionnaire,
} from "./test/fixtures";
import type { WebEventSchedule } from "./types";

function fetchResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(headers),
    json: vi.fn().mockResolvedValue(body),
  } as unknown as Response);
}

const FLOW_ID = "opaque-flow-credential";
const REGISTRATION_ID = "77777777-7777-4777-8777-777777777777";
const EXPIRES_AT = "2026-09-12T18:00:00+03:00";
const PRIVACY_REQUEST_ID = "88888888-8888-4888-8888-888888888888";
const UUID_REFERENCE = { kind: "uuid", value: EVENT_ID } as const;
const SLUG_REFERENCE = { kind: "slug", value: "shabbat-dlya-druzey" } as const;

function envelope<T>(data: T) {
  return { data, error: null, meta: {} };
}

describe("public catalog response", () => {
  const item = {
    event_id: EVENT_ID, title: "Общинная встреча", short_description: "Описание",
    image_url: "https://example.com/image.jpg", location_name: "Москва", category: "community",
    canonical_public_path: "/events/obshchinnaya-vstrecha", occurrence_id: OCCURRENCE_ONE_ID,
    starts_at: "2026-12-20T18:00:00+03:00", ends_at: null, timezone: "Europe/Moscow",
    registration_state: "open",
  };
  const catalogEnvelope = (data: unknown = [item], nextCursor: string | null = null) => ({
    data, error: null, meta: { pagination: { limit: 12, next_cursor: nextCursor, has_more: nextCursor !== null } },
  });
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));

  it("sends period and cursor without credentials or participant data", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(catalogEnvelope([item], "next")));
    await expect(getWebEventCatalog("upcoming")).resolves.toMatchObject({ nextCursor: "next", hasMore: true });
    expect(fetch).toHaveBeenCalledWith("/api/web/catalog/events?period=upcoming&limit=12", expect.objectContaining({ credentials: "omit", method: "GET" }));
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(catalogEnvelope([])));
    await getWebEventCatalog("past", "opaque/cursor");
    expect(String(vi.mocked(fetch).mock.calls[1][0])).toContain("period=past&limit=12&cursor=opaque%2Fcursor");
  });

  it("rejects malformed responses and unsafe canonical paths", async () => {
    for (const body of [catalogEnvelope([{ ...item, canonical_public_path: "//evil.test/events/a" }]),
      catalogEnvelope([{ ...item, registration_state: "unknown" }]),
      { ...catalogEnvelope(), meta: { pagination: { limit: 12, next_cursor: null, has_more: true } } }]) {
      vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(body));
      await expect(getWebEventCatalog("upcoming")).rejects.toMatchObject({ code: "invalid_response" });
    }
  });

  it("drops unsafe image URLs but keeps the event", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(catalogEnvelope([{ ...item, image_url: "javascript:alert(1)" }])));
    await expect(getWebEventCatalog("upcoming")).resolves.toMatchObject({ items: [{ image_url: null }] });
  });
});

function scheduleDocument(): WebEventSchedule {
  return { version: 1, days: [{
    date: "2026-09-25", label: "Канун Суккота и Шаббата", note: null,
    items: [{ time: "09:05", title: "Минха", option_id: null }],
  }] };
}

describe("public schedule response contract", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));

  it.each([undefined, null, scheduleDocument()])("accepts omitted, null, or valid schedule: %j", async (schedule) => {
    const response = eventResponse();
    if (schedule !== undefined) response.event.schedule = schedule;
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope(response)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).resolves.toEqual(response);
  });

  it("requires the public event_kind discriminator", async () => {
    const response = eventResponse();
    delete (response.event as unknown as Record<string, unknown>).event_kind;
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope(response)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toMatchObject({ code: "invalid_response" });
  });

  it("accepts exact limits, leap day, time boundaries and dangling UUIDs", async () => {
    const response = eventResponse();
    const schedule = scheduleDocument();
    const day = schedule.days[0];
    day.date = "2000-02-29";
    day.label = "😀".repeat(200);
    day.note = "x".repeat(200);
    day.items = Array.from({ length: 60 }, (_, index) => ({
      time: index % 2 === 0 ? "00:00" : "23:59",
      title: "x".repeat(200),
      option_id: "00000000-0000-0000-0000-000000000001",
    }));
    schedule.days = Array.from({ length: 30 }, () => day);
    response.event.schedule = schedule;
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope(response)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).resolves.toEqual(response);
  });

  it.each([
    "candle_lighting_moscow",
    "sunset_moscow",
    "tzeit_moscow",
    "havdalah_moscow",
    "torah_reading_parsha",
  ] as const)("accepts allowlisted system_key %s", async (systemKey) => {
    const response = eventResponse();
    const schedule = scheduleDocument();
    schedule.days[0].items[0].system_key = systemKey;
    response.event.schedule = schedule;
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope(response)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).resolves.toEqual(response);
  });

  it.each([undefined, null])("accepts missing or null system_key", async (systemKey) => {
    const response = eventResponse();
    const schedule = scheduleDocument();
    if (systemKey !== undefined) schedule.days[0].items[0].system_key = systemKey;
    response.event.schedule = schedule;
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope(response)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).resolves.toEqual(response);
  });

  const invalidFields: Array<["schedule" | "day" | "item", string, unknown]> = [
    ["schedule", "version", 2], ["schedule", "version", "1"],
    ["schedule", "version", true], ["schedule", "version", undefined],
    ["schedule", "days", null], ["schedule", "days", {}],
    ["schedule", "days", [null]],
    ["schedule", "days", Array(31).fill(scheduleDocument().days[0])],
    ["schedule", "extra", true],
    ...["25.09.2026", "2026/09/25", "2026-9-25", "2026-02-31", "2026-02-29",
      "1900-02-29", "0000-01-01", "2026-00-01", "2026-13-01", "2026-09-00", "2026-09-25\n"]
      .map((value): ["day", string, unknown] => ["day", "date", value]),
    ["day", "items", {}], ["day", "items", null], ["day", "items", [null]],
    ["day", "items", Array(61).fill(scheduleDocument().days[0].items[0])],
    ["day", "label", "x".repeat(201)], ["day", "note", "x".repeat(201)],
    ["day", "label", 1], ["day", "note", false], ["day", "extra", true],
    ...["6:30", "24:00", "12:90", "09:05\n", "09:05:00"]
      .map((value): ["item", string, unknown] => ["item", "time", value]),
    ["item", "title", "x".repeat(201)], ["item", "title", null],
    ["item", "option_id", "invalid"], ["item", "option_id", 1],
    ["item", "option_id", "11111111-1111-4111-8111-111111111111\n"],
    ["item", "system_key", "some_future_unknown_type"],
    ["item", "system_key", 1],
    ["item", "extra", true],
    ["day", "label", undefined], ["day", "note", undefined],
    ["item", "option_id", undefined],
  ];

  it.each(invalidFields)("rejects malformed %s.%s", async (target, field, value) => {
    const response = eventResponse();
    const schedule = scheduleDocument();
    const node = target === "schedule" ? schedule
      : target === "day" ? schedule.days[0] : schedule.days[0].items[0];
    if (value === undefined) delete (node as unknown as Record<string, unknown>)[field];
    else (node as unknown as Record<string, unknown>)[field] = value;
    response.event.schedule = schedule;
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope(response)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toMatchObject({
      code: "invalid_response",
    });
  });

  it.each([[], "invalid", 1, true])("rejects a malformed schedule document: %j", async (schedule) => {
    const response = eventResponse();
    (response.event as unknown as Record<string, unknown>).schedule = schedule;
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope(response)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toMatchObject({ code: "invalid_response" });
  });
});

describe("public event API", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));

  it("uses the public GET contract without credentials", async () => {
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data: eventResponse(), error: null, meta: {} }));
    await getWebEventRegistrationForm(UUID_REFERENCE);
    expect(fetch).toHaveBeenCalledWith(
      `/api/events/${EVENT_ID}/registration-form?channel=web`,
      expect.objectContaining({
        method: "GET",
        credentials: "omit",
        headers: { Accept: "application/json" },
      }),
    );
  });

  it("uses canonical temporary auth endpoints without browser credentials", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse({
        access_token: "temporary-access",
        refresh_token: "temporary-refresh",
        token_type: "bearer",
        expires_at: EXPIRES_AT,
        user: {},
      }))
      .mockImplementationOnce(() => fetchResponse({
        user: { email: "ivan@example.invalid", email_verified_at: EXPIRES_AT },
        profile: { first_name: "Иван", last_name: "Иванов", phone: "+79000000001" },
        memberships: [],
      }))
      .mockImplementationOnce(() => fetchResponse({ ok: true }));

    const tokens = await loginExistingAccount("ivan@example.invalid", "secret-password");
    await expect(getExistingAccount(tokens.access_token)).resolves.toMatchObject({
      email: "ivan@example.invalid",
      first_name: "Иван",
    });
    await logoutExistingAccount(tokens.refresh_token);

    expect(fetch).toHaveBeenNthCalledWith(1, "/api/auth/login", expect.objectContaining({
      method: "POST",
      credentials: "omit",
      body: JSON.stringify({ email: "ivan@example.invalid", password: "secret-password", device_name: "Public web registration" }),
    }));
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/auth/me", expect.objectContaining({
      method: "GET",
      credentials: "omit",
      headers: expect.objectContaining({ Authorization: "Bearer temporary-access" }),
    }));
    expect(fetch).toHaveBeenNthCalledWith(3, "/api/auth/logout", expect.objectContaining({
      credentials: "include",
      body: JSON.stringify({ refresh_token: "temporary-refresh" }),
    }));
  });

  it("uses browser credentials only for the remembered participant flow", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse(envelope({ state: "anonymous", participant: null })))
      .mockImplementationOnce(() => fetchResponse(envelope({ state: "remembered" })))
      .mockImplementationOnce(() => Promise.resolve({ ok: true, status: 204, headers: new Headers() } as unknown as Response))
      .mockImplementationOnce(() => fetchResponse(envelope({ flow_id: FLOW_ID, next_step: "confirm_email", expires_at: EXPIRES_AT, outcome: null, registration: null }), 201))
      .mockImplementationOnce(() => fetchResponse(envelope({
        intent_status: "confirmed",
        registration: {
          id: REGISTRATION_ID, event_id: EVENT_ID, occurrence_id: null,
          status: "confirmed", seats_count: 1, payment_status: "not_required",
          total_amount: 0, total_currency: "RUB",
        },
        account_next_step: "none", set_password_code: null, set_password_expires_at: null, outcome: "created",
      })));

    await expect(getWebParticipantSession()).resolves.toEqual({ state: "anonymous", participant: null });
    await issueWebParticipantSession("real-memory-access-token");
    await deleteWebParticipantSession();
    await createWebRegistrationIntent({
      event_id: EVENT_ID, occurrence_id: null, first_name: "Анна", last_name: "Иванова",
      phone: "+79991234567", email: "anna@example.ru", seats_count: 1,
      option_selections: [], questionnaire_form_id: null, answers: [], legal_acceptances: [],
      account_choice: "without_password", idempotency_key: "opaque-idempotency",
    });
    await confirmWebRegistrationEmail(FLOW_ID, "123456");

    expect(fetch).toHaveBeenNthCalledWith(1, "/api/web/participant-session", expect.objectContaining({ method: "GET", credentials: "include" }));
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/web/participant-session", expect.objectContaining({
      method: "POST", credentials: "include", headers: expect.objectContaining({ Authorization: "Bearer real-memory-access-token" }),
    }));
    expect(fetch).toHaveBeenNthCalledWith(3, "/api/web/participant-session", expect.objectContaining({ method: "DELETE", credentials: "include" }));
    expect(fetch).toHaveBeenNthCalledWith(4, "/api/web/registration-intents", expect.objectContaining({ method: "POST", credentials: "include" }));
    expect(fetch).toHaveBeenNthCalledWith(5, `/api/web/registration-intents/${FLOW_ID}/confirm-email`, expect.objectContaining({ method: "POST", credentials: "include" }));
  });

  it("loads My Tickets only from the canonical authenticated endpoint", async () => {
    const registration = myRegistration();
    (registration.event as unknown as Record<string, unknown>).source_metadata = {
      imported_from: "canonical-api",
    };
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope([registration])));

    await expect(getMyRegistrations("current-memory-access-token")).resolves.toEqual([registration]);
    expect((registration.event as unknown as Record<string, unknown>).community_id).toBe(
      "00000000-0000-0000-0000-000000000001",
    );

    expect(fetch).toHaveBeenCalledWith("/api/me/registrations", expect.objectContaining({
      method: "GET",
      credentials: "omit",
      headers: expect.objectContaining({
        Authorization: "Bearer current-memory-access-token",
      }),
    }));
    expect(vi.mocked(fetch).mock.calls[0][1]).not.toHaveProperty("body");
    expect(String(vi.mocked(fetch).mock.calls[0][0])).not.toContain("email");
  });

  it("rejects malformed My Tickets responses without exposing backend data", async () => {
    const malformed = myRegistration({ payment_status: "unknown" as "paid" });
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope([malformed])));

    await expect(getMyRegistrations("current-memory-access-token")).rejects.toMatchObject({
      name: "PublicApiError",
      code: "invalid_response",
    });
  });

  it.each([
    ["event start", () => myRegistration({ event: { starts_at: "not-a-date" } })],
    ["selected option amount", () => {
      const registration = myRegistration();
      registration.selected_options[0].total_amount = 12.5;
      return registration;
    }],
  ])("rejects a malformed critical My Tickets %s", async (_field, buildRegistration) => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope([buildRegistration()])));

    await expect(getMyRegistrations("current-memory-access-token")).rejects.toMatchObject({
      name: "PublicApiError",
      code: "invalid_response",
    });
  });

  it("accepts a canonical /auth/me response with no profile as incomplete identity", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse({
      user: { email: "ivan@example.invalid", email_verified_at: EXPIRES_AT },
      profile: null,
      memberships: [],
    }));

    await expect(getExistingAccount("temporary-access")).resolves.toEqual({
      email: "ivan@example.invalid",
      email_verified_at: EXPIRES_AT,
      first_name: "",
      last_name: "",
      phone: "",
    });
    expect(fetch).toHaveBeenCalledWith("/api/auth/me", expect.objectContaining({
      headers: expect.objectContaining({ Authorization: "Bearer temporary-access" }),
    }));
  });

  it("uses the slug endpoint without credentials", async () => {
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(eventResponse())));
    await getWebEventRegistrationForm(SLUG_REFERENCE);
    expect(fetch).toHaveBeenCalledWith(
      "/api/web/events/shabbat-dlya-druzey/registration-form",
      expect.objectContaining({ method: "GET", credentials: "omit" }),
    );
  });

  it("parses the current internal_free registration contract", async () => {
    const data = eventResponse();
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).resolves.toEqual(data);
  });

  it("recognizes internal_paid as a contract value without activating the route", async () => {
    const data = eventResponse();
    data.event.registration_mode = "internal_paid";
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).resolves.toEqual(data);
  });

  it.each([undefined, "external_link", "internal_FREE", null])(
    "rejects unsupported registration_mode=%o",
    async (registrationMode) => {
      const data = eventResponse() as unknown as { event: Record<string, unknown> };
      if (registrationMode === undefined) {
        delete data.event.registration_mode;
      } else {
        data.event.registration_mode = registrationMode;
      }
      vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
      await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
    },
  );

  it.each([undefined, null, 0, "false"])(
    "rejects malformed option is_donation=%o",
    async (isDonation) => {
      const data = eventResponse() as unknown as {
        participation_options: Array<Record<string, unknown>>;
      };
      if (isDonation === undefined) {
        delete data.participation_options[0].is_donation;
      } else {
        data.participation_options[0].is_donation = isDonation;
      }
      vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
      await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
    },
  );

  it("rejects incomplete response JSON", async () => {
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data: { event: { id: EVENT_ID } } }));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it("rejects a valid data object without the complete API envelope", async () => {
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data: eventResponse() }));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it("rejects response data belonging to a different event", async () => {
    const data = eventResponse();
    data.event.id = "77777777-7777-4777-8777-777777777777";
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data, error: null, meta: {} }));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it.each([
    ["unknown type", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[0].field_type = "date" as never; }],
    ["duplicate field id", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[1].id = data.questions[0].id; }],
    ["duplicate field key", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[1].field_key = data.questions[0].field_key; }],
    ["invalid option", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[2].options[0] = { value: "bad value", label: "Bad" }; }],
    ["duplicate option", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[2].options[1].value = data.questions[2].options[0].value; }],
    ["text options", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[0].options = [{ value: "x", label: "X" }]; }],
    ["missing select options", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[2].options = []; }],
    ["unsupported validation", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[0].validation = { pattern: 1 }; }],
    ["inverted validation", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[0].validation = { min_length: 5, max_length: 2 }; }],
    ["invalid retention", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions[0].retention_days = 0; }],
    ["malformed form id", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questionnaire_form_id = "not-a-uuid"; }],
    ["null form with questions", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questionnaire_form_id = null; }],
    ["form without questions", (data: ReturnType<typeof responseWithQuestionnaire>) => { data.questions = []; }],
  ])("rejects malformed questionnaire response: %s", async (_name, mutate) => {
    const data = responseWithQuestionnaire();
    mutate(data);
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it.each([
    "https://example.invalid/consent",
    "http://localhost:5174/consent",
    "http://127.0.0.1:5174/consent",
    "http://[::1]:5174/consent",
  ])("accepts safe public URL %s", (value) => {
    expect(isSafePublicUrl(value)).toBe(true);
  });

  it.each([
    "javascript:alert(1)",
    "data:text/html,<h1>unsafe</h1>",
    "file:///tmp/consent.html",
    "blob:https://example.invalid/id",
    "mailto:person@example.invalid",
    "ftp://example.invalid/consent",
    "https://user:password@example.invalid/consent",
    "not a URL",
  ])("rejects unsafe public URL %s", (value) => {
    expect(isSafePublicUrl(value)).toBe(false);
  });

  it.each([
    "https://example.invalid/consent",
    "http://localhost:5174/consent",
    "http://127.0.0.1:5174/consent",
  ])("accepts a response with safe consent URL %s", async (publishedUrl) => {
    const data = eventResponse();
    const consent = data.legal_documents.find((document) => document.document_type === "event_registration_consent");
    if (!consent) throw new Error("Missing consent fixture");
    consent.published_url = publishedUrl;
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data, error: null, meta: {} }));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).resolves.toEqual(data);
  });

  it("rejects a response with an unsafe consent URL", async () => {
    const data = eventResponse();
    const consent = data.legal_documents.find((document) => document.document_type === "event_registration_consent");
    if (!consent) throw new Error("Missing consent fixture");
    consent.published_url = "javascript:alert(1)";
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data, error: null, meta: {} }));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it("rejects a response with an unsafe privacy URL", async () => {
    const data = eventResponse();
    const privacy = data.legal_documents.find((document) => document.document_type === "privacy_policy");
    if (!privacy) throw new Error("Missing privacy fixture");
    privacy.published_url = "data:text/html,unsafe";
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data, error: null, meta: {} }));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it("normalizes an unsafe optional image URL to null", async () => {
    const data = eventResponse();
    data.event.image_url = "file:///tmp/event.jpg";
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ data, error: null, meta: {} }));
    await expect(getWebEventRegistrationForm(UUID_REFERENCE)).resolves.toMatchObject({
      event: { image_url: null },
    });
  });

  it.each([
    "https://example.invalid/events/shabbat",
    "//example.invalid/events/shabbat",
    "/events/shabbat?source=invite",
    "/events/shabbat#details",
    "/events/shabbat/extra",
    "/events/Shabbat",
    "/events/shabbat\\extra",
  ])("rejects malformed canonical_public_path %s", async (canonicalPath) => {
    const data = eventResponse();
    data.canonical_public_path = canonicalPath;
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it.each([null, "false", 0, {}])("strictly rejects resolved_from_alias=%o", async (resolvedFromAlias) => {
    const data = eventResponse() as unknown as Record<string, unknown>;
    data.resolved_from_alias = resolvedFromAlias;
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it.each([
    ["missing mode", (data: Record<string, unknown>) => { delete data.occurrence_selection_mode; }],
    ["unknown mode", (data: Record<string, unknown>) => { data.occurrence_selection_mode = "browser_guess"; }],
    ["missing default", (data: Record<string, unknown>) => { delete data.default_occurrence_id; }],
    ["foreign default", (data: Record<string, unknown>) => { data.default_occurrence_id = REGISTRATION_ID; }],
    ["missing state hint", (data: Record<string, unknown>) => { delete data.next_registration_state_check_at; }],
    ["invalid state hint", (data: Record<string, unknown>) => { data.next_registration_state_check_at = "tomorrow"; }],
    ["timezone-less state hint", (data: Record<string, unknown>) => { data.next_registration_state_check_at = "2026-08-11T10:00:00"; }],
    ["none with multiple occurrences", (data: Record<string, unknown>) => { data.occurrence_selection_mode = "none"; }],
    ["user selection with a default", (data: Record<string, unknown>) => { data.default_occurrence_id = OCCURRENCE_ONE_ID; }],
    ["nearest occurrences without a default", (data: Record<string, unknown>) => { data.occurrence_selection_mode = "nearest"; }],
  ])("rejects an invalid occurrence selection contract: %s", async (_name, mutate) => {
    const data = responseWithOccurrences();
    mutate(data as unknown as Record<string, unknown>);
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it("accepts fail-closed nearest when no suitable occurrence remains", async () => {
    const data = eventResponse("unavailable");
    data.occurrence_selection_mode = "nearest";
    data.default_occurrence_id = null;
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).resolves.toEqual(data);
  });

  it("rejects empty nearest unless registration is unavailable", async () => {
    const data = eventResponse("open");
    data.occurrence_selection_mode = "nearest";
    data.default_occurrence_id = null;
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope(data)));
    await expect(getWebEventRegistrationForm(SLUG_REFERENCE)).rejects.toBeInstanceOf(PublicApiError);
  });

  it("validates intent, resend, status, and confirm response envelopes at runtime", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse(envelope({ flow_id: FLOW_ID, next_step: "confirm_email", expires_at: EXPIRES_AT, outcome: null, registration: null }), 201))
      .mockImplementationOnce(() => fetchResponse(envelope({ next_step: "confirm_email", expires_at: EXPIRES_AT })))
      .mockImplementationOnce(() => fetchResponse(envelope({ state: "email_verification_required", expires_at: EXPIRES_AT, registration: null, account_next_step: null, outcome: null })))
      .mockImplementationOnce(() => fetchResponse(envelope({
        intent_status: "confirmed",
        registration: {
          id: REGISTRATION_ID,
          event_id: EVENT_ID,
          occurrence_id: null,
          status: "confirmed",
          seats_count: 1,
          payment_status: "not_required",
          total_amount: 0,
          total_currency: "RUB",
        },
        account_next_step: "none",
        set_password_code: null,
        set_password_expires_at: null,
        outcome: "already_registered",
      })));

    await expect(createWebRegistrationIntent({
      event_id: EVENT_ID,
      occurrence_id: null,
      first_name: "Анна",
      last_name: "Иванова",
      phone: "+79991234567",
      email: "anna@example.ru",
      seats_count: 1,
      option_selections: [],
      questionnaire_form_id: null,
      answers: [],
      legal_acceptances: [],
      account_choice: "without_password",
      idempotency_key: "opaque-idempotency",
    })).resolves.toMatchObject({ flow_id: FLOW_ID });
    await expect(resendWebRegistrationCode(FLOW_ID)).resolves.toMatchObject({ next_step: "confirm_email" });
    await expect(getWebRegistrationIntentStatus(FLOW_ID)).resolves.toMatchObject({ state: "email_verification_required" });
    await expect(confirmWebRegistrationEmail(FLOW_ID, "123456")).resolves.toMatchObject({ account_next_step: "none", outcome: "already_registered" });
  });

  it.each([
    ["missing payment status", (registration: Record<string, unknown>) => { delete registration.payment_status; }],
    ["unknown payment status", (registration: Record<string, unknown>) => { registration.payment_status = "awaiting_payment"; }],
    ["fractional total", (registration: Record<string, unknown>) => { registration.total_amount = 10.5; }],
    ["negative total", (registration: Record<string, unknown>) => { registration.total_amount = -1; }],
    ["amount without currency", (registration: Record<string, unknown>) => { registration.total_currency = null; }],
    ["currency without amount", (registration: Record<string, unknown>) => { registration.total_amount = null; }],
  ])("rejects malformed registration payment result: %s", async (_name, mutate) => {
    const registration: Record<string, unknown> = {
      id: REGISTRATION_ID,
      event_id: EVENT_ID,
      occurrence_id: null,
      status: "pending",
      seats_count: 1,
      payment_status: "pending",
      total_amount: 3000,
      total_currency: "RUB",
    };
    mutate(registration);
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope({
      intent_status: "confirmed",
      registration,
      account_next_step: "none",
      set_password_code: null,
      set_password_expires_at: null,
    })));

    await expect(confirmWebRegistrationEmail(FLOW_ID, "123456"))
      .rejects.toMatchObject({ code: "invalid_response" });
  });

  it.each([
    ["intent", () => createWebRegistrationIntent({} as never)],
    ["status", () => getWebRegistrationIntentStatus(FLOW_ID)],
    ["resend", () => resendWebRegistrationCode(FLOW_ID)],
    ["confirm", () => confirmWebRegistrationEmail(FLOW_ID, "123456")],
  ])("rejects malformed successful %s JSON", async (_name, request) => {
    vi.mocked(fetch).mockImplementation(() => fetchResponse(envelope({ unexpected: true })));
    await expect(request()).rejects.toMatchObject({ code: "invalid_response" });
  });

  it("uses browser credentials only when confirming a password boundary", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse({ ok: true }))
      .mockImplementationOnce(() => fetchResponse({ ok: true }));
    await expect(requestSetPassword("person@example.test")).resolves.toEqual({ ok: true });
    await expect(confirmSetPassword("opaque-set-password-code", "password123")).resolves.toEqual({ ok: true });
    expect(vi.mocked(fetch).mock.calls).toEqual([
      ["/api/auth/request-set-password", expect.objectContaining({ method: "POST", credentials: "omit" })],
      ["/api/auth/confirm-set-password", expect.objectContaining({ method: "POST", credentials: "include" })],
    ]);
  });

  it("uses unauthenticated password-reset endpoints with exact payloads", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse({ ok: true }))
      .mockImplementationOnce(() => fetchResponse({ ok: true }));
    await expect(requestPasswordReset("person@example.test")).resolves.toEqual({ ok: true });
    await expect(confirmPasswordReset("person@example.test", "123456", "new-password-123")).resolves.toEqual({ ok: true });
    expect(fetch).toHaveBeenNthCalledWith(1, "/api/auth/request-password-reset", expect.objectContaining({
      method: "POST", credentials: "omit", body: JSON.stringify({ email: "person@example.test" }),
    }));
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/auth/confirm-password-reset", expect.objectContaining({
      method: "POST", credentials: "omit",
      body: JSON.stringify({ email: "person@example.test", code: "123456", new_password: "new-password-123" }),
    }));
    for (const [, init] of vi.mocked(fetch).mock.calls) {
      expect(init?.headers).not.toHaveProperty("Authorization");
    }
  });

  it("rejects malformed auth success and preserves safe error code plus Retry-After", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse({ ok: "yes" }))
      .mockImplementationOnce(() => fetchResponse({ data: null, error: { code: "resend_cooldown", message: "hidden" }, meta: {} }, 429, { "Retry-After": "17" }));
    await expect(requestSetPassword("person@example.test")).rejects.toMatchObject({ code: "invalid_response" });
    await expect(resendWebRegistrationCode(FLOW_ID)).rejects.toMatchObject({ code: "resend_cooldown", retryAfterSeconds: 17 });
  });

  it("rejects a malformed error envelope instead of exposing its message", async () => {
    vi.mocked(fetch).mockImplementation(() => fetchResponse({ message: "sensitive backend detail" }, 409));
    await expect(getWebRegistrationIntentStatus(FLOW_ID)).rejects.toMatchObject({ code: "invalid_response" });
  });

  it("keeps privacy code requests public and validates the privacy session", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse(envelope({ accepted: true }), 202))
      .mockImplementationOnce(() => fetchResponse(envelope({
        privacy_session_token: "privacy-session-token",
        token_type: "bearer",
        scope: "privacy_self_service",
        expires_at: EXPIRES_AT,
      })));

    await expect(requestPrivacyAccessCode("  IVAN@example.invalid ")).resolves.toEqual({ accepted: true });
    await expect(confirmPrivacyAccessCode("IVAN@example.invalid", "123456")).resolves.toMatchObject({
      privacy_session_token: "privacy-session-token",
    });

    expect(fetch).toHaveBeenNthCalledWith(1, "/api/privacy/access/request", expect.objectContaining({
      method: "POST",
      credentials: "omit",
      body: JSON.stringify({ email: "ivan@example.invalid" }),
    }));
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/privacy/access/confirm", expect.objectContaining({
      method: "POST",
      credentials: "omit",
      body: JSON.stringify({ email: "ivan@example.invalid", code: "123456" }),
    }));
    for (const call of vi.mocked(fetch).mock.calls) {
      expect(call[1]?.headers).not.toHaveProperty("Authorization");
    }
  });

  it("uses only the privacy bearer for deletion request creation and erasure confirmation", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse(envelope({
        id: PRIVACY_REQUEST_ID,
        community_id: "00000000-0000-0000-0000-000000000001",
        request_type: "deletion",
        message: null,
        status: "open",
        resolution_note: null,
        resolved_at: null,
        created_at: EXPIRES_AT,
        updated_at: EXPIRES_AT,
      }), 201))
      .mockImplementationOnce(() => fetchResponse(envelope({
        request_id: PRIVACY_REQUEST_ID,
        state: "deletion_pending",
        processing_stopped_at: EXPIRES_AT,
        cancelled_at: null,
        registrations_require_reregistration_after_cancel: true,
      })));

    await expect(createDeletionPrivacyRequest("privacy-session-token")).resolves.toMatchObject({
      id: PRIVACY_REQUEST_ID,
    });
    await expect(confirmPrivacyErasure(PRIVACY_REQUEST_ID, "privacy-session-token")).resolves.toMatchObject({
      state: "deletion_pending",
    });

    expect(fetch).toHaveBeenNthCalledWith(1, "/api/privacy/requests", expect.objectContaining({
      headers: expect.objectContaining({ Authorization: "Bearer privacy-session-token" }),
      body: JSON.stringify({ request_type: "deletion" }),
    }));
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      `/api/privacy/requests/${PRIVACY_REQUEST_ID}/confirm-erasure`,
      expect.objectContaining({
        headers: expect.objectContaining({ Authorization: "Bearer privacy-session-token" }),
        body: JSON.stringify({ confirmation: "delete_my_data" }),
      }),
    );
    expect(JSON.stringify(vi.mocked(fetch).mock.calls)).not.toContain("normal-account-access-token");
  });

  it("rejects a malformed deletion-request community UUID", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(envelope({
      id: PRIVACY_REQUEST_ID,
      community_id: "not-a-uuid",
      request_type: "deletion",
      message: null,
      status: "open",
      resolution_note: null,
      resolved_at: null,
      created_at: EXPIRES_AT,
      updated_at: EXPIRES_AT,
    }), 201));

    await expect(createDeletionPrivacyRequest("privacy-session-token")).rejects.toMatchObject({
      code: "invalid_response",
    });
  });

  it("rejects malformed privacy responses and maps transport failures safely", async () => {
    vi.mocked(fetch)
      .mockImplementationOnce(() => fetchResponse(envelope({ accepted: "yes" }), 202))
      .mockRejectedValueOnce(new Error("raw network detail"));

    await expect(requestPrivacyAccessCode("ivan@example.invalid")).rejects.toMatchObject({
      code: "invalid_response",
    });
    await expect(requestPrivacyAccessCode("ivan@example.invalid")).rejects.toMatchObject({
      code: "network_error",
      message: "Public API request failed",
    });
  });
});

describe("participant lineage declaration client", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));

  function lineageBody(overrides: Record<string, unknown> = {}) {
    return envelope({
      state: "none",
      values: [],
      declared_at: null,
      updated_at: null,
      ...overrides,
    });
  }

  it("reads the declaration with cookie credentials", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(lineageBody({
      state: "declared",
      values: ["giyur", "mother"],
      declared_at: EXPIRES_AT,
      updated_at: EXPIRES_AT,
    })));
    await expect(getLineageDeclaration()).resolves.toMatchObject({ state: "declared" });
    expect(fetch).toHaveBeenCalledWith("/api/web/participant-profile/lineage", expect.objectContaining({
      method: "GET",
      credentials: "include",
    }));
  });

  it("rejects a declaration payload with an unknown lineage value", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(lineageBody({
      state: "declared",
      values: ["some_other_relative"],
    })));
    await expect(getLineageDeclaration()).rejects.toMatchObject({ code: "invalid_response" });
  });

  it("submits the declaration with the legal acceptance and cookie credentials", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse(lineageBody({
      state: "declared",
      values: ["giyur"],
      declared_at: EXPIRES_AT,
      updated_at: EXPIRES_AT,
    })));
    await putLineageDeclaration(["giyur"], {
      document_id: "55555555-5555-4555-8555-555555555555",
      content_hash: "lineage-consent-hash",
    });
    expect(fetch).toHaveBeenCalledWith("/api/web/participant-profile/lineage", expect.objectContaining({
      method: "PUT",
      credentials: "include",
      body: JSON.stringify({
        values: ["giyur"],
        legal_acceptance: {
          document_id: "55555555-5555-4555-8555-555555555555",
          content_hash: "lineage-consent-hash",
        },
      }),
    }));
  });

  it("maps a validation_error response to a typed rejection", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => fetchResponse({
      data: null,
      error: { code: "validation_error", message: "consent document mismatch" },
      meta: {},
    }, 422));
    await expect(putLineageDeclaration(["giyur"], {
      document_id: "55555555-5555-4555-8555-555555555555",
      content_hash: "stale-hash",
    })).rejects.toMatchObject({ code: "validation_error" });
  });

  it("withdraws the declaration on a 204 response with cookie credentials", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => Promise.resolve({
      ok: true, status: 204, headers: new Headers(),
    } as unknown as Response));
    await deleteLineageDeclaration();
    expect(fetch).toHaveBeenCalledWith("/api/web/participant-profile/lineage", expect.objectContaining({
      method: "DELETE",
      credentials: "include",
    }));
  });

  it("rejects withdrawal when the endpoint does not confirm with 204", async () => {
    vi.mocked(fetch).mockImplementationOnce(() => Promise.resolve({
      ok: false, status: 401, headers: new Headers(),
    } as unknown as Response));
    await expect(deleteLineageDeclaration()).rejects.toMatchObject({
      code: "lineage_declaration_delete_failed",
    });
  });
});
