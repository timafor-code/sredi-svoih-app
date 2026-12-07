import type {
  AccountNextStep,
  ApiResponse,
  AuthCodeResult,
  DeletionPrivacyRequest,
  LineageDeclaration,
  LineageLegalAcceptance,
  LineageValue,
  MyRegistration,
  MyRegistrationPaymentStatus,
  MyRegistrationStatus,
  OccurrenceSelectionMode,
  PrivacyAccessAccepted,
  PrivacyErasureLifecycle,
  PrivacySession,
  WebEventRegistrationFormResponse,
  WebEventCatalogItem,
  WebEventCatalogPage,
  WebEventCatalogPeriod,
  WebEventCatalogState,
  WebEventSchedule,
  WebEventSystemKey,
  WebRegistrationConfirmResult,
  WebRegistrationIntentCreated,
  WebRegistrationIntentRequest,
  WebRegistrationIntentStatus,
  WebRegistrationLegalDocument,
  WebRegistrationOccurrence,
  WebRegistrationOutcome,
  WebRegistrationParticipationOption,
  WebRegistrationPaymentStatus,
  WebQuestionnaireField,
  WebRegistrationResendResult,
  WebRegistrationResult,
  WebRegistrationMode,
  WebRegistrationState,
  WebParticipantSession,
} from "./types";
import type { ExistingAccountIdentity, TemporaryAuthTokens } from "./types";
import {
  isCanonicalPublicPath,
  type EventRoute,
  UUID_PATTERN,
} from "./route";

const REGISTRATION_STATES = new Set<WebRegistrationState>([
  "open",
  "not_yet_open",
  "closed",
  "full",
  "unavailable",
]);
const CATALOG_STATES = new Set<WebEventCatalogState>([...REGISTRATION_STATES, "past"]);

const OCCURRENCE_SELECTION_MODES = new Set<OccurrenceSelectionMode>([
  "none",
  "user_select",
  "nearest",
]);

const REGISTRATION_MODES = new Set<WebRegistrationMode>([
  "internal_free",
  "internal_paid",
]);

const EVENT_SCHEDULE_SYSTEM_KEYS = new Set<WebEventSystemKey>([
  "candle_lighting_moscow",
  "sunset_moscow",
  "tzeit_moscow",
  "havdalah_moscow",
  "torah_reading_parsha",
]);

const LINEAGE_VALUES = new Set<LineageValue>([
  "maternal_grandmother",
  "maternal_grandfather",
  "paternal_grandmother",
  "paternal_grandfather",
  "father",
  "mother",
  "giyur",
  "unknown",
]);

const PAYMENT_STATUSES = new Set<WebRegistrationPaymentStatus>([
  "not_required",
  "pending",
  "succeeded",
  "failed",
  "cancelled",
  "refunded",
  "paid",
]);

const REGISTRATION_OUTCOMES = new Set<WebRegistrationOutcome>([
  "created",
  "already_registered",
]);

const MY_REGISTRATION_STATUSES = new Set<MyRegistrationStatus>([
  "pending",
  "confirmed",
  "waitlisted",
  "cancelled",
  "rejected",
  "attended",
  "no_show",
]);

const MY_REGISTRATION_PAYMENT_STATUSES = new Set<MyRegistrationPaymentStatus>([
  "not_required",
  "pending",
  "succeeded",
  "failed",
  "cancelled",
  "refunded",
  "paid",
]);

const PRIVACY_REQUEST_STATUSES = new Set([
  "open",
  "reviewed",
  "resolved",
  "rejected",
  "closed",
]);

const PRIVACY_REQUEST_TIMEOUT_MS = 15_000;

export class RegistrationUnavailableError extends Error {}
export class PublicApiError extends Error {
  readonly code: string;
  readonly status: number | null;
  readonly retryAfterSeconds: number | null;

  constructor(code = "invalid_response", status: number | null = null, retryAfterSeconds: number | null = null) {
    super("Public API request failed");
    this.name = "PublicApiError";
    this.code = code;
    this.status = status;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

const LOCAL_HTTP_HOSTNAMES = new Set(["localhost", "127.0.0.1", "[::1]"]);

export function isSafePublicUrl(value: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return false;
  }

  if (!parsed.hostname || parsed.username || parsed.password) return false;
  if (parsed.protocol === "https:") return true;
  return parsed.protocol === "http:" && LOCAL_HTTP_HOSTNAMES.has(parsed.hostname.toLowerCase());
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isNullableString(value: unknown): value is string | null {
  return typeof value === "string" || value === null;
}

function isNullableNumber(value: unknown): value is number | null {
  return typeof value === "number" || value === null;
}

function isNullableBoolean(value: unknown): value is boolean | null {
  return typeof value === "boolean" || value === null;
}

function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

const POSTGRESQL_UUID_SHAPE_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function isPostgresqlUuid(value: unknown): value is string {
  return typeof value === "string" && POSTGRESQL_UUID_SHAPE_PATTERN.test(value);
}

function isScheduleText(value: unknown): value is string {
  // Count Unicode code points, matching the server's 200-character limit.
  return typeof value === "string" && [...value].length <= 200;
}

function isScheduleDate(value: unknown): value is string {
  if (typeof value !== "string" || value.length !== 10
    || !/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value)) return false;
  const [year, month, day] = value.split("-").map(Number);
  if (year < 1 || month < 1 || month > 12) return false;
  const leapYear = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const daysInMonth = [31, leapYear ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return day >= 1 && day <= daysInMonth[month - 1];
}

function isSchedule(value: unknown): value is WebEventSchedule {
  return isRecord(value)
    && Object.keys(value).every((key) => ["version", "days"].includes(key))
    && value.version === 1
    && Array.isArray(value.days)
    && value.days.length <= 30
    && value.days.every((day: unknown) => isRecord(day)
      && Object.keys(day).every((key) => ["date", "label", "note", "items"].includes(key))
      && isScheduleDate(day.date)
      && (day.label === null || isScheduleText(day.label))
      && (day.note === null || isScheduleText(day.note))
      && Array.isArray(day.items)
      && day.items.length <= 60
      && day.items.every((item: unknown) => isRecord(item)
        && Object.keys(item).every((key) => ["time", "title", "option_id", "system_key"].includes(key))
        && typeof item.time === "string" && item.time.length === 5
        && /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(item.time)
        && isScheduleText(item.title)
        && (item.option_id === null
          || (isPostgresqlUuid(item.option_id) && item.option_id.length === 36))
        && (item.system_key === undefined
          || item.system_key === null
          || (typeof item.system_key === "string" && EVENT_SCHEDULE_SYSTEM_KEYS.has(item.system_key as WebEventSystemKey)))));
}

function isDateTime(value: unknown): value is string {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function isNullableDateTime(value: unknown): value is string | null {
  return value === null || isDateTime(value);
}

const ZONED_DATE_TIME_PATTERN =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;

function isNullableZonedDateTime(value: unknown): value is string | null {
  return value === null
    || (typeof value === "string"
      && ZONED_DATE_TIME_PATTERN.test(value)
      && Number.isFinite(Date.parse(value)));
}

function isState(value: unknown): value is WebRegistrationState {
  return typeof value === "string" && REGISTRATION_STATES.has(value as WebRegistrationState);
}

function isOccurrenceSelectionMode(value: unknown): value is OccurrenceSelectionMode {
  return typeof value === "string"
    && OCCURRENCE_SELECTION_MODES.has(value as OccurrenceSelectionMode);
}

function isRegistrationMode(value: unknown): value is WebRegistrationMode {
  return typeof value === "string"
    && REGISTRATION_MODES.has(value as WebRegistrationMode);
}

const ACCOUNT_NEXT_STEPS = new Set<AccountNextStep>([
  "none",
  "set_password",
  "sign_in",
  "request_set_password",
]);

function isAccountNextStep(value: unknown): value is AccountNextStep {
  return typeof value === "string" && ACCOUNT_NEXT_STEPS.has(value as AccountNextStep);
}

function isNullableRegistrationOutcome(value: unknown): value is WebRegistrationOutcome | null {
  return value === null || (typeof value === "string" && REGISTRATION_OUTCOMES.has(value as WebRegistrationOutcome));
}

function isOpaqueCredential(value: unknown): value is string {
  return typeof value === "string" && value.length >= 8 && value.length <= 2048;
}

function isRegistrationResult(value: unknown): value is WebRegistrationResult {
  if (!isRecord(value)) return false;
  const hasAmount = typeof value.total_amount === "number"
    && Number.isInteger(value.total_amount)
    && value.total_amount >= 0;
  const hasCurrency = typeof value.total_currency === "string"
    && value.total_currency.trim().length > 0;
  return isUuid(value.id)
    && isUuid(value.event_id)
    && (value.occurrence_id === null || isUuid(value.occurrence_id))
    && ["confirmed", "pending", "waitlisted", "attended"].includes(String(value.status))
    && Number.isInteger(value.seats_count)
    && typeof value.seats_count === "number"
    && value.seats_count >= 1
    && typeof value.payment_status === "string"
    && PAYMENT_STATUSES.has(value.payment_status as WebRegistrationPaymentStatus)
    && ((value.total_amount === null && value.total_currency === null)
      || (hasAmount && hasCurrency));
}

function isIntentCreated(value: unknown): value is WebRegistrationIntentCreated {
  if (!isRecord(value)) return false;
  return isOpaqueCredential(value.flow_id)
    && (value.next_step === "confirm_email" || value.next_step === "completed")
    && isDateTime(value.expires_at)
    && isNullableRegistrationOutcome(value.outcome)
    && (value.registration === null || isRegistrationResult(value.registration));
}

function isResendResult(value: unknown): value is WebRegistrationResendResult {
  return isRecord(value)
    && value.next_step === "confirm_email"
    && isDateTime(value.expires_at);
}

function isConfirmResult(value: unknown): value is WebRegistrationConfirmResult {
  if (!isRecord(value)
    || value.intent_status !== "confirmed"
    || !isRegistrationResult(value.registration)
    || !isAccountNextStep(value.account_next_step)
    || !isNullableDateTime(value.set_password_expires_at)
    || !isNullableRegistrationOutcome(value.outcome)) return false;
  if (value.account_next_step === "set_password") {
    return isOpaqueCredential(value.set_password_code) && isDateTime(value.set_password_expires_at);
  }
  return value.set_password_code === null;
}

function isIntentStatus(value: unknown): value is WebRegistrationIntentStatus {
  if (!isRecord(value)
    || !["email_verification_required", "confirmed", "not_available"].includes(String(value.state))
    || !isNullableDateTime(value.expires_at)
    || !(value.registration === null || isRegistrationResult(value.registration))
    || !(value.account_next_step === null || isAccountNextStep(value.account_next_step))
    || !isNullableRegistrationOutcome(value.outcome)) return false;
  if (value.state === "confirmed") {
    return isRegistrationResult(value.registration) && isAccountNextStep(value.account_next_step);
  }
  return value.registration === null && value.account_next_step === null;
}

function isAuthCodeResult(value: unknown): value is AuthCodeResult {
  return isRecord(value) && value.ok === true;
}

function isRememberedParticipant(value: unknown): boolean {
  return isRecord(value)
    && typeof value.first_name === "string"
    && typeof value.last_name === "string"
    && typeof value.phone === "string"
    && typeof value.email === "string";
}

function isWebParticipantSession(value: unknown): value is WebParticipantSession {
  return isRecord(value)
    && ((value.state === "anonymous" && value.participant === null)
      || (value.state === "remembered" && isRememberedParticipant(value.participant)));
}

function isParticipantSessionIssued(value: unknown): value is { state: "remembered" } {
  return isRecord(value) && value.state === "remembered";
}

function isPrivacyAccessAccepted(value: unknown): value is PrivacyAccessAccepted {
  return isRecord(value) && value.accepted === true;
}

function isLineageDeclaration(value: unknown): value is LineageDeclaration {
  return isRecord(value)
    && (value.state === "none" || value.state === "declared")
    && Array.isArray(value.values)
    && value.values.every((item) => LINEAGE_VALUES.has(item as LineageValue))
    && isNullableDateTime(value.declared_at)
    && isNullableDateTime(value.updated_at);
}

function isPrivacySession(value: unknown): value is PrivacySession {
  return isRecord(value)
    && isOpaqueCredential(value.privacy_session_token)
    && value.token_type === "bearer"
    && value.scope === "privacy_self_service"
    && isDateTime(value.expires_at);
}

function isDeletionPrivacyRequest(value: unknown): value is DeletionPrivacyRequest {
  return isRecord(value)
    && isUuid(value.id)
    && value.request_type === "deletion"
    && (value.community_id === null || isPostgresqlUuid(value.community_id))
    && (value.message === null || typeof value.message === "string")
    && typeof value.status === "string"
    && PRIVACY_REQUEST_STATUSES.has(value.status)
    && (value.resolution_note === null || typeof value.resolution_note === "string")
    && isNullableDateTime(value.resolved_at)
    && isDateTime(value.created_at)
    && isDateTime(value.updated_at);
}

function isPrivacyErasureLifecycle(value: unknown): value is PrivacyErasureLifecycle {
  return isRecord(value)
    && isUuid(value.request_id)
    && (value.state === "deletion_pending" || value.state === "cancelled")
    && isDateTime(value.processing_stopped_at)
    && isNullableDateTime(value.cancelled_at)
    && value.registrations_require_reregistration_after_cancel === true;
}

function isErrorEnvelope(value: unknown): value is { error: { code: string } } {
  return isRecord(value)
    && value.data === null
    && isRecord(value.error)
    && typeof value.error.code === "string"
    && typeof value.error.message === "string"
    && isRecord(value.meta);
}

function isOccurrence(value: unknown): value is WebRegistrationOccurrence {
  if (!isRecord(value)) return false;
  return isUuid(value.id)
    && isUuid(value.event_id)
    && isNullableString(value.title)
    && isDateTime(value.starts_at)
    && isNullableDateTime(value.ends_at)
    && typeof value.timezone === "string"
    && isNullableDateTime(value.registration_opens_at)
    && isNullableDateTime(value.registration_closes_at)
    && isNullableNumber(value.capacity)
    && isNullableBoolean(value.waitlist_enabled)
    && isNullableBoolean(value.requires_approval)
    && isState(value.registration_state);
}

function hasValidOccurrenceSelectionContract(
  value: Record<string, unknown>,
): boolean {
  if (!isOccurrenceSelectionMode(value.occurrence_selection_mode)
    || !(value.default_occurrence_id === null || isUuid(value.default_occurrence_id))
    || !isNullableZonedDateTime(value.next_registration_state_check_at)
    || !Array.isArray(value.occurrences)
    || !value.occurrences.every(isOccurrence)) return false;

  const occurrenceIds = value.occurrences.map((occurrence) => occurrence.id.toLowerCase());
  const defaultOccurrenceId = value.default_occurrence_id?.toLowerCase() ?? null;
  if (defaultOccurrenceId !== null && !occurrenceIds.includes(defaultOccurrenceId)) return false;

  switch (value.occurrence_selection_mode) {
    case "none":
      return occurrenceIds.length === 0
        ? defaultOccurrenceId === null
        : occurrenceIds.length === 1 && defaultOccurrenceId === occurrenceIds[0];
    case "user_select":
      return occurrenceIds.length > 1 && defaultOccurrenceId === null;
    case "nearest":
      return occurrenceIds.length > 0
        ? defaultOccurrenceId !== null
        : defaultOccurrenceId === null && value.registration_state === "unavailable";
  }
}

function isOption(value: unknown): value is WebRegistrationParticipationOption {
  if (!isRecord(value)) return false;
  return isUuid(value.id)
    && isUuid(value.event_id)
    && typeof value.title === "string"
    && isNullableString(value.description)
    && typeof value.price_amount === "number"
    && typeof value.price_currency === "string"
    && typeof value.option_type === "string"
    && isNullableNumber(value.seat_limit)
    && typeof value.allow_quantity === "boolean"
    && typeof value.min_quantity === "number"
    && typeof value.max_quantity === "number"
    && Number.isInteger(value.min_quantity)
    && Number.isInteger(value.max_quantity)
    && value.min_quantity >= 1
    && value.max_quantity >= value.min_quantity
    && typeof value.is_donation === "boolean"
    && typeof value.counts_toward_capacity === "boolean"
    && isNullableString(value.group_key)
    && Number.isInteger(value.sort_order);
}

function isLegalDocument(value: unknown): value is WebRegistrationLegalDocument {
  if (!isRecord(value)) return false;
  return isUuid(value.id)
    && (value.document_type === "event_registration_consent"
      || value.document_type === "privacy_policy"
      || value.document_type === "special_category_consent")
    && typeof value.version === "string"
    && typeof value.title === "string"
    && typeof value.content_hash === "string"
    && typeof value.published_url === "string"
    && isSafePublicUrl(value.published_url)
    && isDateTime(value.effective_at);
}

const QUESTIONNAIRE_FIELD_TYPES = new Set([
  "short_text",
  "long_text",
  "single_select",
  "multi_select",
  "boolean",
]);
const FIELD_KEY_PATTERN = /^[a-z][a-z0-9_]{0,63}$/;
const OPTION_VALUE_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;

function hasExactKeys(value: Record<string, unknown>, keys: string[]): boolean {
  const actual = Object.keys(value).sort();
  return actual.length === keys.length
    && keys.slice().sort().every((key, index) => key === actual[index]);
}

function isBoundedInteger(value: unknown, minimum: number, maximum: number): value is number {
  return typeof value === "number"
    && Number.isInteger(value)
    && value >= minimum
    && value <= maximum;
}

function isQuestionnaireField(value: unknown): value is WebQuestionnaireField {
  if (!isRecord(value) || !hasExactKeys(value, [
    "id",
    "field_key",
    "field_type",
    "label",
    "required",
    "purpose",
    "retention_days",
    "options",
    "validation",
    "sort_order",
  ])) return false;
  if (!isUuid(value.id)
    || typeof value.field_key !== "string"
    || !FIELD_KEY_PATTERN.test(value.field_key)
    || typeof value.field_type !== "string"
    || !QUESTIONNAIRE_FIELD_TYPES.has(value.field_type)
    || typeof value.label !== "string"
    || value.label.length === 0
    || typeof value.required !== "boolean"
    || typeof value.purpose !== "string"
    || value.purpose.length === 0
    || !isBoundedInteger(value.retention_days, 1, 36500)
    || !isBoundedInteger(value.sort_order, 0, 100000)
    || !Array.isArray(value.options)
    || !isRecord(value.validation)) return false;

  const options = value.options;
  if (!options.every((option) => isRecord(option)
    && hasExactKeys(option, ["value", "label"])
    && typeof option.value === "string"
    && OPTION_VALUE_PATTERN.test(option.value)
    && typeof option.label === "string"
    && option.label.length > 0)) return false;
  const optionValues = options.map((option) => String((option as Record<string, unknown>).value));
  if (new Set(optionValues).size !== optionValues.length) return false;

  const validation = value.validation;
  const validationKeys = Object.keys(validation);
  const isText = value.field_type === "short_text" || value.field_type === "long_text";
  const isMulti = value.field_type === "multi_select";
  const allowedKeys = isText
    ? new Set(["min_length", "max_length"])
    : isMulti
      ? new Set(["min_selections", "max_selections"])
      : new Set<string>();
  if (validationKeys.some((key) => !allowedKeys.has(key))) return false;
  if (validationKeys.some((key) => !isBoundedInteger(validation[key], 0, 10000))) return false;
  const lower = isText ? validation.min_length : validation.min_selections;
  const upper = isText ? validation.max_length : validation.max_selections;
  if (typeof lower === "number" && typeof upper === "number" && upper < lower) return false;
  if (isMulti && (
    (typeof lower === "number" && lower > options.length)
    || (typeof upper === "number" && upper > options.length)
  )) return false;
  const isSelect = value.field_type === "single_select" || isMulti;
  return isSelect ? options.length > 0 : options.length === 0;
}

export function isWebEventRegistrationFormResponse(
  value: unknown,
): value is WebEventRegistrationFormResponse {
  if (!isRecord(value) || !isRecord(value.event)) return false;
  const event = value.event;
  return isCanonicalPublicPath(value.canonical_public_path)
    && typeof value.resolved_from_alias === "boolean"
    && isUuid(event.id)
    && typeof event.event_kind === "string"
    && event.event_kind.length > 0
    && typeof event.title === "string"
    && isNullableString(event.subtitle)
    && isNullableString(event.description)
    && isNullableString(event.short_description)
    && (event.schedule === undefined || event.schedule === null || isSchedule(event.schedule))
    && isDateTime(event.starts_at)
    && isNullableDateTime(event.ends_at)
    && isNullableString(event.timezone)
    && isNullableString(event.location_name)
    && isNullableString(event.address)
    && isNullableString(event.image_url)
    && typeof event.category === "string"
    && isRegistrationMode(event.registration_mode)
    && isNullableNumber(event.capacity)
    && typeof event.waitlist_enabled === "boolean"
    && typeof event.requires_approval === "boolean"
    && isState(value.registration_state)
    && hasValidOccurrenceSelectionContract(value)
    && Array.isArray(value.occurrences)
    && value.occurrences.every(isOccurrence)
    && Array.isArray(value.participation_options)
    && value.participation_options.every(isOption)
    && Array.isArray(value.legal_documents)
    && value.legal_documents.every(isLegalDocument)
    && (value.questionnaire_form_id === null || isUuid(value.questionnaire_form_id))
    && Array.isArray(value.questions)
    && value.questions.every(isQuestionnaireField)
    && (value.questionnaire_form_id === null ? value.questions.length === 0 : value.questions.length > 0)
    && new Set(value.questions.map((question) => question.id.toLowerCase())).size === value.questions.length
    && new Set(value.questions.map((question) => question.field_key)).size === value.questions.length
    && value.legal_documents.filter(
      (document) => isRecord(document) && document.document_type === "event_registration_consent",
    ).length === 1
    && value.legal_documents.filter(
      (document) => isRecord(document) && document.document_type === "privacy_policy",
    ).length <= 1
    && value.occurrences.every(
      (occurrence) => occurrence.event_id.toLowerCase() === String(event.id).toLowerCase(),
    )
    && value.participation_options.every(
      (option) => option.event_id.toLowerCase() === String(event.id).toLowerCase(),
    );
}

function normalizedBaseUrl(): string {
  return (import.meta.env.VITE_WEB_API_BASE_URL || "/api").replace(/\/+$/, "");
}

function isCatalogItem(value: unknown): value is WebEventCatalogItem {
  return isRecord(value)
    && isUuid(value.event_id)
    && typeof value.title === "string"
    && isNullableString(value.short_description)
    && isNullableString(value.image_url)
    && isNullableString(value.location_name)
    && typeof value.category === "string"
    && isCanonicalPublicPath(value.canonical_public_path)
    && (value.occurrence_id === null || isUuid(value.occurrence_id))
    && isDateTime(value.starts_at)
    && isNullableDateTime(value.ends_at)
    && isNullableString(value.timezone)
    && typeof value.registration_state === "string"
    && CATALOG_STATES.has(value.registration_state as WebEventCatalogState);
}

export async function getWebEventCatalog(
  period: WebEventCatalogPeriod,
  cursor?: string,
  signal?: AbortSignal,
): Promise<WebEventCatalogPage> {
  const params = new URLSearchParams({ period, limit: "12" });
  if (cursor !== undefined) params.set("cursor", cursor);
  const response = await fetch(`${normalizedBaseUrl()}/web/catalog/events?${params}`, {
    method: "GET", headers: { Accept: "application/json" }, credentials: "omit", signal,
  });
  const body = await readJson(response);
  if (!response.ok) {
    if (!isErrorEnvelope(body)) throw new PublicApiError("invalid_response", response.status);
    throw new PublicApiError(body.error.code, response.status, retryAfterSeconds(response));
  }
  if (!isRecord(body) || body.error !== null || !Array.isArray(body.data)
    || !body.data.every(isCatalogItem) || !isRecord(body.meta)
    || !isRecord(body.meta.pagination)) throw new PublicApiError("invalid_response", response.status);
  const pagination = body.meta.pagination;
  if (pagination.limit !== 12 || typeof pagination.has_more !== "boolean"
    || !(pagination.next_cursor === null || (typeof pagination.next_cursor === "string" && pagination.next_cursor.length > 0))
    || pagination.has_more !== (pagination.next_cursor !== null)) {
    throw new PublicApiError("invalid_response", response.status);
  }
  return {
    items: body.data.map((item: WebEventCatalogItem) => ({
      ...item, image_url: item.image_url && isSafePublicUrl(item.image_url) ? item.image_url : null,
    })),
    nextCursor: pagination.next_cursor as string | null,
    hasMore: pagination.has_more as boolean,
  };
}

export async function getWebEventRegistrationForm(
  reference: Pick<EventRoute, "kind" | "value">,
  signal?: AbortSignal,
): Promise<WebEventRegistrationFormResponse> {
  const path = reference.kind === "uuid"
    ? `/events/${encodeURIComponent(reference.value)}/registration-form?channel=web`
    : `/web/events/${encodeURIComponent(reference.value)}/registration-form`;
  const response = await fetch(
    `${normalizedBaseUrl()}${path}`,
    {
      method: "GET",
      headers: { Accept: "application/json" },
      credentials: "omit",
      signal,
    },
  );

  if (response.status === 404) {
    throw new RegistrationUnavailableError();
  }
  if (!response.ok) {
    throw new PublicApiError();
  }

  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new PublicApiError();
  }

  if (
    !isRecord(body)
    || body.error !== null
    || !isRecord(body.meta)
    || !isWebEventRegistrationFormResponse(body.data)
    || (reference.kind === "uuid"
      && body.data.event.id.toLowerCase() !== reference.value.toLowerCase())
  ) {
    throw new PublicApiError();
  }

  const data = (body as ApiResponse<WebEventRegistrationFormResponse>).data;
  return {
    ...data,
    event: {
      ...data.event,
      image_url: data.event.image_url && isSafePublicUrl(data.event.image_url)
        ? data.event.image_url
        : null,
    },
  };
}

function retryAfterSeconds(response: Response): number | null {
  const value = response.headers.get("Retry-After");
  if (!value) return null;
  const seconds = Number(value);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.ceil(seconds);
  const date = Date.parse(value);
  if (!Number.isFinite(date)) return null;
  return Math.max(0, Math.ceil((date - Date.now()) / 1000));
}

async function readJson(response: Response): Promise<unknown> {
  try {
    return await response.json();
  } catch {
    throw new PublicApiError("invalid_response", response.status);
  }
}

async function publicJsonRequest<T>(
  path: string,
  init: RequestInit,
  validator: (value: unknown) => value is T,
  credentials: RequestCredentials = "omit",
): Promise<T> {
  const response = await fetch(`${normalizedBaseUrl()}${path}`, {
    ...init,
    headers: {
      Accept: "application/json",
      ...(init.body === undefined ? {} : { "Content-Type": "application/json" }),
      ...init.headers,
    },
    credentials,
  });
  const body = await readJson(response);
  if (!response.ok) {
    if (!isErrorEnvelope(body)) throw new PublicApiError("invalid_response", response.status);
    throw new PublicApiError(body.error.code, response.status, retryAfterSeconds(response));
  }
  if (!isRecord(body) || body.error !== null || !isRecord(body.meta) || !validator(body.data)) {
    throw new PublicApiError("invalid_response", response.status);
  }
  return body.data;
}

async function authJsonRequest<T>(
  path: string,
  init: RequestInit,
  validator: (value: unknown) => value is T,
  credentials: RequestCredentials = "omit",
): Promise<T> {
  const response = await fetch(`${normalizedBaseUrl()}${path}`, {
    ...init,
    headers: {
      Accept: "application/json",
      ...(init.body === undefined ? {} : { "Content-Type": "application/json" }),
      ...init.headers,
    },
    credentials,
  });
  const body = await readJson(response);
  if (!response.ok) {
    if (!isErrorEnvelope(body)) throw new PublicApiError("invalid_response", response.status);
    throw new PublicApiError(body.error.code, response.status, retryAfterSeconds(response));
  }
  if (!validator(body)) throw new PublicApiError("invalid_response", response.status);
  return body;
}

function normalizePrivacyEmail(email: string): string {
  const normalized = email.trim().toLowerCase();
  if (!normalized) throw new PublicApiError("invalid_request");
  return normalized;
}

function normalizePrivacySessionToken(token: string): string {
  const normalized = token.trim();
  if (!normalized) throw new PublicApiError("privacy_session_required");
  return normalized;
}

async function privacyJsonRequest<T>(
  path: string,
  body: Record<string, string>,
  validator: (value: unknown) => value is T,
  privacySessionToken: string | null,
): Promise<T> {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), PRIVACY_REQUEST_TIMEOUT_MS);

  try {
    const response = await fetch(`${normalizedBaseUrl()}${path}`, {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        ...(privacySessionToken === null
          ? {}
          : { Authorization: `Bearer ${normalizePrivacySessionToken(privacySessionToken)}` }),
      },
      credentials: "omit",
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    const responseBody = await readJson(response);
    if (!response.ok) {
      if (!isErrorEnvelope(responseBody)) {
        throw new PublicApiError("invalid_response", response.status);
      }
      throw new PublicApiError(
        responseBody.error.code,
        response.status,
        retryAfterSeconds(response),
      );
    }
    if (
      !isRecord(responseBody)
      || responseBody.error !== null
      || !isRecord(responseBody.meta)
      || !validator(responseBody.data)
    ) {
      throw new PublicApiError("invalid_response", response.status);
    }
    return responseBody.data;
  } catch (error: unknown) {
    if (error instanceof PublicApiError) throw error;
    throw new PublicApiError(controller.signal.aborted ? "request_timeout" : "network_error");
  } finally {
    window.clearTimeout(timeoutId);
  }
}

function isTemporaryAuthTokens(value: unknown): value is TemporaryAuthTokens {
  return isRecord(value)
    && typeof value.access_token === "string"
    && value.access_token.length > 0
    && typeof value.refresh_token === "string"
    && value.refresh_token.length > 0
    && typeof value.expires_at === "string";
}

function isExistingAccountMe(value: unknown): value is {
  user: { email: string | null; email_verified_at: string | null };
  profile: { first_name: string | null; last_name: string | null; phone: string | null } | null;
} {
  if (!isRecord(value) || !isRecord(value.user)) return false;
  const validUser = (value.user.email === null || typeof value.user.email === "string")
    && (value.user.email_verified_at === null || typeof value.user.email_verified_at === "string");
  if (!validUser || value.profile === null) return validUser && value.profile === null;
  return isRecord(value.profile)
    && (value.profile.first_name === null || typeof value.profile.first_name === "string")
    && (value.profile.last_name === null || typeof value.profile.last_name === "string")
    && (value.profile.phone === null || typeof value.profile.phone === "string");
}

function isMyRegistrationEvent(value: unknown): value is MyRegistration["event"] {
  return isRecord(value)
    && typeof value.title === "string"
    && value.title.trim().length > 0
    && isDateTime(value.starts_at)
    && isNullableDateTime(value.ends_at)
    && isNullableString(value.timezone)
    && isNullableString(value.location_name)
    && isNullableString(value.address);
}

function isMyRegistrationOccurrence(value: unknown): value is NonNullable<MyRegistration["occurrence"]> {
  return isRecord(value)
    && isNullableString(value.title)
    && isDateTime(value.starts_at)
    && isNullableDateTime(value.ends_at)
    && typeof value.timezone === "string"
    && value.timezone.trim().length > 0;
}

function isMyRegistrationSelectedOption(value: unknown): value is MyRegistration["selected_options"][number] {
  return isRecord(value)
    && isUuid(value.id)
    && typeof value.title_snapshot === "string"
    && value.title_snapshot.trim().length > 0
    && isNullableString(value.description_snapshot)
    && Number.isInteger(value.quantity)
    && typeof value.quantity === "number"
    && value.quantity >= 1
    && Number.isInteger(value.total_amount)
    && typeof value.total_amount === "number"
    && value.total_amount >= 0
    && typeof value.currency === "string"
    && value.currency.trim().length > 0
    && typeof value.counts_toward_capacity === "boolean"
    && Number.isInteger(value.seats_count)
    && typeof value.seats_count === "number"
    && value.seats_count >= 0
    && typeof value.is_donation === "boolean";
}

function isMyRegistration(value: unknown): value is MyRegistration {
  if (!isRecord(value)) return false;

  const hasValidTotal = (value.total_amount === null && value.total_currency === null)
    || (typeof value.total_amount === "number"
      && Number.isInteger(value.total_amount)
      && value.total_amount >= 0
      && typeof value.total_currency === "string"
      && value.total_currency.trim().length > 0);
  if (!isUuid(value.id)
    || !isUuid(value.event_id)
    || !(value.occurrence_id === null || isUuid(value.occurrence_id))
  ) return false;

  if (typeof value.status !== "string"
    || !MY_REGISTRATION_STATUSES.has(value.status as MyRegistrationStatus)
    || typeof value.seats_count !== "number"
    || !Number.isInteger(value.seats_count)
    || value.seats_count < 1
    || !Array.isArray(value.guest_names)
    || !isDateTime(value.registered_at)
    || typeof value.payment_status !== "string"
    || !MY_REGISTRATION_PAYMENT_STATUSES.has(value.payment_status as MyRegistrationPaymentStatus)
    || !isMyRegistrationEvent(value.event)
    || !Array.isArray(value.selected_options)
    || !value.selected_options.every(isMyRegistrationSelectedOption)
    || !hasValidTotal) return false;

  if (value.occurrence === null) return value.occurrence_id === null;
  return isMyRegistrationOccurrence(value.occurrence)
    && value.occurrence_id !== null;
}

async function authCodeRequest(
  path: string,
  body: Record<string, string>,
  credentials: RequestCredentials = "omit",
): Promise<AuthCodeResult> {
  const response = await fetch(`${normalizedBaseUrl()}${path}`, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    credentials,
    body: JSON.stringify(body),
  });
  const responseBody = await readJson(response);
  if (!response.ok) {
    if (!isErrorEnvelope(responseBody)) throw new PublicApiError("invalid_response", response.status);
    throw new PublicApiError(responseBody.error.code, response.status, retryAfterSeconds(response));
  }
  if (!isAuthCodeResult(responseBody)) throw new PublicApiError("invalid_response", response.status);
  return responseBody;
}

export function createWebRegistrationIntent(
  payload: WebRegistrationIntentRequest,
  accessToken?: string,
): Promise<WebRegistrationIntentCreated> {
  return publicJsonRequest(
    "/web/registration-intents",
    {
      method: "POST",
      body: JSON.stringify(payload),
      headers: accessToken ? { Authorization: `Bearer ${accessToken}` } : undefined,
    },
    isIntentCreated,
    "include",
  );
}

export function getWebParticipantSession(): Promise<WebParticipantSession> {
  return publicJsonRequest(
    "/web/participant-session",
    { method: "GET" },
    isWebParticipantSession,
    "include",
  );
}

export function issueWebParticipantSession(accessToken: string): Promise<void> {
  return publicJsonRequest(
    "/web/participant-session",
    { method: "POST", headers: { Authorization: `Bearer ${accessToken}` } },
    isParticipantSessionIssued,
    "include",
  ).then(() => undefined);
}

export async function deleteWebParticipantSession(): Promise<void> {
  const response = await fetch(`${normalizedBaseUrl()}/web/participant-session`, {
    method: "DELETE",
    headers: { Accept: "application/json" },
    credentials: "include",
  });
  if (response.status !== 204) {
    throw new PublicApiError("participant_session_delete_failed", response.status);
  }
}

export function getLineageDeclaration(): Promise<LineageDeclaration> {
  return publicJsonRequest(
    "/web/participant-profile/lineage",
    { method: "GET" },
    isLineageDeclaration,
    "include",
  );
}

export function putLineageDeclaration(
  values: LineageValue[],
  legalAcceptance: LineageLegalAcceptance,
): Promise<LineageDeclaration> {
  return publicJsonRequest(
    "/web/participant-profile/lineage",
    {
      method: "PUT",
      body: JSON.stringify({ values, legal_acceptance: legalAcceptance }),
    },
    isLineageDeclaration,
    "include",
  );
}

export async function deleteLineageDeclaration(): Promise<void> {
  const response = await fetch(`${normalizedBaseUrl()}/web/participant-profile/lineage`, {
    method: "DELETE",
    headers: { Accept: "application/json" },
    credentials: "include",
  });
  if (response.status !== 204) {
    throw new PublicApiError("lineage_declaration_delete_failed", response.status);
  }
}

export function loginExistingAccount(email: string, password: string): Promise<TemporaryAuthTokens> {
  return authJsonRequest(
    "/auth/login",
    {
      method: "POST",
      body: JSON.stringify({ email, password, device_name: "Public web registration" }),
    },
    isTemporaryAuthTokens,
  );
}

export async function getExistingAccount(accessToken: string): Promise<ExistingAccountIdentity> {
  const result = await authJsonRequest(
    "/auth/me",
    { method: "GET", headers: { Authorization: `Bearer ${accessToken}` } },
    isExistingAccountMe,
  );
  return {
    email: result.user.email ?? "",
    email_verified_at: result.user.email_verified_at,
    first_name: result.profile?.first_name ?? "",
    last_name: result.profile?.last_name ?? "",
    phone: result.profile?.phone ?? "",
  };
}

export function getMyRegistrations(
  accessToken: string,
  signal?: AbortSignal,
): Promise<MyRegistration[]> {
  return publicJsonRequest(
    "/me/registrations",
    {
      method: "GET",
      headers: { Authorization: `Bearer ${accessToken}` },
      signal,
    },
    (value): value is MyRegistration[] => Array.isArray(value) && value.every(isMyRegistration),
  );
}

export async function logoutExistingAccount(refreshToken: string): Promise<void> {
  await authJsonRequest(
    "/auth/logout",
    { method: "POST", body: JSON.stringify({ refresh_token: refreshToken }) },
    (value): value is { ok: boolean } => isRecord(value) && value.ok === true,
    "include",
  );
}

export function requestPrivacyAccessCode(email: string): Promise<PrivacyAccessAccepted> {
  return privacyJsonRequest(
    "/privacy/access/request",
    { email: normalizePrivacyEmail(email) },
    isPrivacyAccessAccepted,
    null,
  );
}

export function confirmPrivacyAccessCode(email: string, code: string): Promise<PrivacySession> {
  if (!/^\d{6}$/.test(code)) throw new PublicApiError("invalid_request");
  return privacyJsonRequest(
    "/privacy/access/confirm",
    { email: normalizePrivacyEmail(email), code },
    isPrivacySession,
    null,
  );
}

export function createDeletionPrivacyRequest(
  privacySessionToken: string,
): Promise<DeletionPrivacyRequest> {
  return privacyJsonRequest(
    "/privacy/requests",
    { request_type: "deletion" },
    isDeletionPrivacyRequest,
    privacySessionToken,
  );
}

export async function confirmPrivacyErasure(
  requestId: string,
  privacySessionToken: string,
): Promise<PrivacyErasureLifecycle> {
  const normalizedRequestId = requestId.trim();
  if (!isUuid(normalizedRequestId)) throw new PublicApiError("invalid_request");
  const lifecycle = await privacyJsonRequest(
    `/privacy/requests/${encodeURIComponent(normalizedRequestId)}/confirm-erasure`,
    { confirmation: "delete_my_data" },
    isPrivacyErasureLifecycle,
    privacySessionToken,
  );
  if (lifecycle.request_id !== normalizedRequestId) {
    throw new PublicApiError("invalid_response");
  }
  return lifecycle;
}

export function getWebRegistrationIntentStatus(
  flowId: string,
): Promise<WebRegistrationIntentStatus> {
  return publicJsonRequest(
    `/web/registration-intents/${encodeURIComponent(flowId)}/status`,
    { method: "GET" },
    isIntentStatus,
  );
}

export function resendWebRegistrationCode(
  flowId: string,
): Promise<WebRegistrationResendResult> {
  return publicJsonRequest(
    `/web/registration-intents/${encodeURIComponent(flowId)}/resend-code`,
    { method: "POST" },
    isResendResult,
  );
}

export function confirmWebRegistrationEmail(
  flowId: string,
  code: string,
): Promise<WebRegistrationConfirmResult> {
  return publicJsonRequest(
    `/web/registration-intents/${encodeURIComponent(flowId)}/confirm-email`,
    { method: "POST", body: JSON.stringify({ code }) },
    isConfirmResult,
    "include",
  );
}

export function requestSetPassword(email: string): Promise<AuthCodeResult> {
  return authCodeRequest("/auth/request-set-password", { email });
}

export function requestPasswordReset(email: string): Promise<AuthCodeResult> {
  return authCodeRequest("/auth/request-password-reset", { email });
}

export function confirmPasswordReset(
  email: string,
  code: string,
  newPassword: string,
): Promise<AuthCodeResult> {
  return authCodeRequest("/auth/confirm-password-reset", {
    email,
    code,
    new_password: newPassword,
  });
}

export function confirmSetPassword(
  code: string,
  newPassword: string,
  email?: string,
): Promise<AuthCodeResult> {
  return authCodeRequest("/auth/confirm-set-password", {
    ...(email ? { email } : {}),
    code,
    new_password: newPassword,
  }, "include");
}
