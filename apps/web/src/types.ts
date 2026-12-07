export type WebRegistrationState =
  | "open"
  | "not_yet_open"
  | "closed"
  | "full"
  | "unavailable";

export type WebEventCatalogPeriod = "upcoming" | "past";
export type WebEventCatalogState = WebRegistrationState | "past";
export type WebEventCatalogItem = {
  event_id: string;
  title: string;
  short_description: string | null;
  image_url: string | null;
  location_name: string | null;
  category: string;
  canonical_public_path: string;
  occurrence_id: string | null;
  starts_at: string;
  ends_at: string | null;
  timezone: string | null;
  registration_state: WebEventCatalogState;
};
export type WebEventCatalogPage = {
  items: WebEventCatalogItem[];
  nextCursor: string | null;
  hasMore: boolean;
};

export type OccurrenceSelectionMode = "none" | "user_select" | "nearest";

export type WebRegistrationMode = "internal_free" | "internal_paid";

export const WEB_EVENT_SYSTEM_KEYS = [
  "candle_lighting_moscow",
  "sunset_moscow",
  "tzeit_moscow",
  "havdalah_moscow",
  "torah_reading_parsha",
] as const;
export type WebEventSystemKey = (typeof WEB_EVENT_SYSTEM_KEYS)[number];

export type ApiResponse<T> = {
  data: T;
  error: null;
  meta: Record<string, unknown>;
};

export type ApiErrorResponse = {
  data: null;
  error: {
    code: string;
    message: string;
    details?: Record<string, unknown> | null;
  };
  meta: Record<string, unknown>;
};

export type WebEventScheduleItem = {
  time: string;
  title: string;
  option_id: string | null;
  system_key?: WebEventSystemKey | null;
};

export type WebEventScheduleDay = {
  date: string;
  label: string | null;
  note: string | null;
  items: WebEventScheduleItem[];
};

export type WebEventSchedule = {
  version: 1;
  days: WebEventScheduleDay[];
};

export type WebRegistrationEvent = {
  schedule?: WebEventSchedule | null;
  id: string;
  event_kind: string;
  title: string;
  subtitle: string | null;
  description: string | null;
  short_description: string | null;
  starts_at: string;
  ends_at: string | null;
  timezone: string | null;
  location_name: string | null;
  address: string | null;
  image_url: string | null;
  category: string;
  registration_mode: WebRegistrationMode;
  capacity: number | null;
  waitlist_enabled: boolean;
  requires_approval: boolean;
};

export type WebRegistrationOccurrence = {
  id: string;
  event_id: string;
  title: string | null;
  starts_at: string;
  ends_at: string | null;
  timezone: string;
  registration_opens_at: string | null;
  registration_closes_at: string | null;
  capacity: number | null;
  waitlist_enabled: boolean | null;
  requires_approval: boolean | null;
  registration_state: WebRegistrationState;
};

export type WebRegistrationParticipationOption = {
  id: string;
  event_id: string;
  title: string;
  description: string | null;
  price_amount: number;
  price_currency: string;
  option_type: string;
  seat_limit: number | null;
  allow_quantity: boolean;
  min_quantity: number;
  max_quantity: number;
  is_donation: boolean;
  counts_toward_capacity: boolean;
  group_key: string | null;
  sort_order: number;
};

export type WebRegistrationLegalDocument = {
  id: string;
  document_type:
    | "event_registration_consent"
    | "privacy_policy"
    | "special_category_consent";
  version: string;
  title: string;
  content_hash: string;
  published_url: string;
  effective_at: string;
};

export type WebQuestionnaireFieldType =
  | "short_text"
  | "long_text"
  | "single_select"
  | "multi_select"
  | "boolean";

export type WebQuestionnaireOption = {
  value: string;
  label: string;
};

export type WebQuestionnaireField = {
  id: string;
  field_key: string;
  field_type: WebQuestionnaireFieldType;
  label: string;
  required: boolean;
  purpose: string;
  retention_days: number;
  options: WebQuestionnaireOption[];
  validation: Record<string, number>;
  sort_order: number;
};

export type WebEventRegistrationFormResponse = {
  canonical_public_path: string;
  resolved_from_alias: boolean;
  event: WebRegistrationEvent;
  registration_state: WebRegistrationState;
  occurrence_selection_mode: OccurrenceSelectionMode;
  default_occurrence_id: string | null;
  next_registration_state_check_at: string | null;
  occurrences: WebRegistrationOccurrence[];
  participation_options: WebRegistrationParticipationOption[];
  legal_documents: WebRegistrationLegalDocument[];
  questionnaire_form_id: string | null;
  questions: WebQuestionnaireField[];
};

export type AccountChoice = "without_password" | "create_account";

export type TemporaryAuthTokens = {
  access_token: string;
  refresh_token: string;
  expires_at: string;
};

export type ExistingAccountIdentity = {
  email: string;
  email_verified_at: string | null;
  first_name: string;
  last_name: string;
  phone: string;
};

export type RememberedParticipantIdentity = {
  first_name: string;
  last_name: string;
  phone: string;
  email: string;
};

export type WebParticipantSession =
  | { state: "anonymous"; participant: null }
  | { state: "remembered"; participant: RememberedParticipantIdentity };

export type LineageValue =
  | "maternal_grandmother"
  | "maternal_grandfather"
  | "paternal_grandmother"
  | "paternal_grandfather"
  | "father"
  | "mother"
  | "giyur"
  | "unknown";

export type LineageDeclaration = {
  state: "none" | "declared";
  values: LineageValue[];
  declared_at: string | null;
  updated_at: string | null;
};

export type LineageLegalAcceptance = {
  document_id: string;
  content_hash: string;
};

export type PrivacyAccessAccepted = {
  accepted: true;
};

export type PrivacySession = {
  privacy_session_token: string;
  token_type: "bearer";
  scope: "privacy_self_service";
  expires_at: string;
};

export type DeletionPrivacyRequest = {
  id: string;
  request_type: "deletion";
};

export type PrivacyErasureLifecycle = {
  request_id: string;
  state: "deletion_pending" | "cancelled";
  processing_stopped_at: string;
  cancelled_at: string | null;
  registrations_require_reregistration_after_cancel: true;
};

export type MyRegistrationStatus =
  | "pending"
  | "confirmed"
  | "waitlisted"
  | "cancelled"
  | "rejected"
  | "attended"
  | "no_show";

export type MyRegistrationPaymentStatus =
  | "not_required"
  | "pending"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "refunded"
  | "paid";

export type MyRegistrationEvent = {
  title: string;
  starts_at: string;
  ends_at: string | null;
  timezone: string | null;
  location_name: string | null;
  address: string | null;
};

export type MyRegistrationOccurrence = {
  title: string | null;
  starts_at: string;
  ends_at: string | null;
  timezone: string;
};

export type MyRegistrationSelectedOption = {
  id: string;
  title_snapshot: string;
  description_snapshot: string | null;
  quantity: number;
  total_amount: number;
  currency: string;
  counts_toward_capacity: boolean;
  seats_count: number;
  is_donation: boolean;
};

export type MyRegistration = {
  id: string;
  event_id: string;
  occurrence_id: string | null;
  status: MyRegistrationStatus;
  seats_count: number;
  guest_names: unknown[];
  registered_at: string;
  payment_status: MyRegistrationPaymentStatus;
  event: MyRegistrationEvent;
  occurrence: MyRegistrationOccurrence | null;
  selected_options: MyRegistrationSelectedOption[];
  total_amount: number | null;
  total_currency: string | null;
};

export type WebOptionSelection = {
  option_id: string;
  quantity: number;
};

export type WebLegalAcceptance = {
  document_id: string;
  content_hash: string;
};

export type WebQuestionnaireAnswerValue = string | boolean | string[];

export type WebQuestionnaireAnswer = {
  field_id: string;
  value: WebQuestionnaireAnswerValue;
};

export type WebRegistrationIntentRequest = {
  event_id: string;
  occurrence_id: string | null;
  first_name: string;
  last_name: string;
  phone: string;
  email: string;
  seats_count: number;
  option_selections: WebOptionSelection[];
  questionnaire_form_id: string | null;
  answers: WebQuestionnaireAnswer[];
  legal_acceptances: WebLegalAcceptance[];
  account_choice: AccountChoice;
  idempotency_key: string;
};

export type WebRegistrationIntentCreated = {
  flow_id: string;
  next_step: "confirm_email" | "completed";
  expires_at: string;
  outcome: WebRegistrationOutcome | null;
  registration: WebRegistrationResult | null;
};

export type WebRegistrationStatus = "confirmed" | "pending" | "waitlisted" | "attended";

export type WebRegistrationPaymentStatus =
  | "not_required"
  | "pending"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "refunded"
  | "paid";

export type WebRegistrationOutcome = "created" | "already_registered";

export type WebRegistrationResult = {
  id: string;
  event_id: string;
  occurrence_id: string | null;
  status: WebRegistrationStatus;
  seats_count: number;
  payment_status: WebRegistrationPaymentStatus;
  total_amount: number | null;
  total_currency: string | null;
};

export type AccountNextStep = "none" | "set_password" | "sign_in" | "request_set_password";

export type WebRegistrationConfirmResult = {
  intent_status: "confirmed";
  registration: WebRegistrationResult;
  account_next_step: AccountNextStep;
  set_password_code: string | null;
  set_password_expires_at: string | null;
  outcome: WebRegistrationOutcome | null;
};

export type WebRegistrationIntentStatus = {
  state: "email_verification_required" | "confirmed" | "not_available";
  expires_at: string | null;
  registration: WebRegistrationResult | null;
  account_next_step: AccountNextStep | null;
  outcome: WebRegistrationOutcome | null;
};

export type WebRegistrationResendResult = {
  next_step: "confirm_email";
  expires_at: string;
};

export type AuthCodeResult = {
  ok: true;
};
