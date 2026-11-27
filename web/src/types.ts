// Canonical entity types, hand-mirrored from server/adapters/base.py.

export type ServerStatus = 'running' | 'off' | 'rebuilding' | 'unknown';
export type TrafficCounting = 'outgoing_only' | 'ingress_and_egress';

export interface Money {
  amount: string; // decimal serialized as string
  currency: string;
  vat_inclusive: boolean | null;
}

export interface Allowance {
  included_bytes: number | null;
  used_bytes: number | null;
  counting: TrafficCounting | null;
  window: string | null;
  reset_at: string | null;
  overage_price: Money | null;
  projected_overage_cost: Money | null;
}

export interface Facet {
  label: string;
  value: string;
}

/** One public address. `primary` is the server's own IP - never changed or
 *  released by the panel; the others are the swappable extras. */
export interface IpAddress {
  address: string;
  version: number;
  primary: boolean;
  kind: string;
  provider_ip_id: string | null;
  monthly_price: Money | null;
}

/** What acquiring one IP costs, in the provider's own billing unit. */
export interface IpCost {
  price: Money | null;
  per: 'hour' | 'month' | 'purchase';
  note: string | null;
}

export interface Server {
  provider_id: string;
  name: string;
  adapter: string;
  account_id: number;
  status: ServerStatus;
  ipv4: string | null;
  region: string | null;
  server_type: string | null;
  created: string | null;
  labels: Record<string, string> | null;
  monthly_price: Money | null;
  allowance: Allowance | null;
  facets: Facet[];
  not_exposed: string[];
  ips?: IpAddress[];
  // cache metadata (added by the API)
  last_seen_at?: string;
  traffic_history?: { day: string; bytes_used: number }[];
}

export interface FleetAccount {
  id: number;
  adapter: string;
  name: string;
  enabled: boolean;
  servers: Server[];
}

export interface SyncInfo {
  last_success_at: string | null;
  last_error: string | null;
  interval_minutes: number;
}

export interface FleetResponse {
  accounts: FleetAccount[];
  sync: Record<string, SyncInfo>;
  in_progress_actions: {
    id: number; account_id: number; provider_id: string; kind: string; created_at: string;
  }[];
}

export interface AccountRow {
  id: number;
  adapter: string;
  name: string;
  enabled: number;
  purchases_enabled: number;
  created_at: string;
  last4: string | null;
  scope: string | null;
  cred_created: string | null;
  last_used_at: string | null;
  last_success_at: string | null;
  last_error: string | null;
}

export interface CredentialField {
  name: string;
  label: string;
  secret: boolean;
  default: string | null;
  help: string | null;
}

export interface AdapterInfo {
  key: string;
  display_name: string;
  capabilities: string[];
  /** fleet adapters: the inputs of the add-account form */
  credential_fields?: CredentialField[];
  /** fleet adapters: real server orders are wired (provision) */
  orders?: boolean;
  /** fleet adapters: an order must carry an SSH public key (the provider
   *  keeps none the panel could attach) */
  order_ssh_key?: boolean;
  /** catalog providers only: 'live' | 'seeded' */
  source?: 'live' | 'seeded';
}

export interface UserRow {
  id: number;
  username: string;
  role: 'admin' | 'viewer';
  disabled: number;
  created_at: string;
}

export interface ActionRow {
  id: number;
  account_id: number;
  provider_id: string;
  kind: string;
  status: 'in_progress' | 'done' | 'failed';
  detail: string | null;
  created_at: string;
  completed_at: string | null;
  username: string | null;
}

export interface AuditRow {
  id: number;
  action: string;
  target: string;
  before_state: string | null;
  after_state: string | null;
  created_at: string;
  username: string | null;
}

export const CAPABILITY_LABELS: Record<string, string> = {
  power_on: 'Power on',
  power_off: 'Power off',
  reboot: 'Reboot',
  shutdown: 'Shutdown',
  rename: 'Rename',
  relabel: 'Edit labels',
  firewall: 'Firewall',
  rebuild: 'Rebuild',
  delete: 'Delete',
  set_password: 'Set root password',
  ip_add: 'Add IP',
  ip_release: 'Release IP',
  ip_change: 'Change IP',
};

/** "€0.0038 / hour", "€3.57 / month", "price on order / purchase" */
export const IP_COST_PER: Record<IpCost['per'], string> = {
  hour: 'per hour while it exists',
  month: 'per month',
  purchase: 'per purchase',
};

// ---- v2: catalog + orders ----

export interface IpOffer {
  kind: string;
  included: number;
  price: Money | null;
  limit: number | null;
  note: string | null;
}

export interface Plan {
  adapter: string;
  name: string;
  location: string;
  cpu_cores: number | null;
  cpu_arch: string | null;
  ram_gb: number | null;
  disk_gb: number | null;
  disk_type: string | null;
  price_monthly: Money | null;
  price_hourly: Money | null;
  included_traffic_bytes: number | null;
  counting: TrafficCounting | null;
  traffic_note?: string | null;
  overage_price: Money | null;
  extra_ip: IpOffer | null;
  billing_model: string;
  deprecated: boolean;
}

export interface OrderRow {
  id: number;
  mode: 'prototype' | 'real';
  status: 'draft' | 'confirmed' | 'executing' | 'awaiting_payment' | 'provisioned' | 'failed'
    | 'cancelled';
  kind: 'server' | 'ip';
  adapter: string;
  account_id: number | null;
  plan_name: string;
  location: string;
  options: string;      // JSON
  plan_snapshot: string; // JSON
  estimated_monthly: string; // JSON {amount, currency, partial}
  resulting_provider_id: string | null;
  target_provider_id: string | null;  // kind=ip: the server the IP is for
  provider_ref: string | null;        // the provider's own order id
  pay_url: string | null;             // awaiting_payment: where to pay
  requested_by: number;
  username: string | null;
  created_at: string;
  updated_at: string;
}

// ---- billing: per-account snapshot (server/adapters/base.py Billing) ----

export interface Invoice {
  id: string;
  date: string | null;
  due_date: string | null;
  total: Money | null;
  open_amount: Money | null;
  status: string;            // the provider's own word, rendered verbatim
  url: string | null;
}

export interface Renewal {
  provider_id: string;
  name: string;
  date: string | null;
  auto: boolean | null;
}

export interface Billing {
  model: string;
  balance: Money | null;
  month_to_date: Money | null;
  upcoming: Money | null;
  invoices: Invoice[];
  unpaid_orders: Invoice[];
  renewals: Renewal[];
  not_exposed: string[];
}

export interface BillingAccountRow {
  account_id: number;
  adapter: string;
  name: string;
  enabled: number;
  billing: Billing | null;
  fetched_at: string | null;
  last_error: string | null;
  supported: boolean;
  low_balance_threshold: string | null;
}

// ---- traffic hooks (server/hooks.py) ----

/** A traffic-allowance webhook. Header VALUES are secret - only their
 *  names ever reach the client. */
export interface HookRow {
  id: number;
  name: string;
  url: string;
  events: ('warn' | 'over')[];
  warn_pct: number;
  adapter: string | null;
  account_id: number | null;
  provider_id: string | null;
  header_names: string[];
  extra: Record<string, unknown> | null;
  enabled: boolean;
  created_at: string;
  updated_at: string;
  last_delivery: {
    event: string;
    status: 'delivered' | 'failed';
    response_status: number | null;
    error: string | null;
    created_at: string;
  } | null;
}

export interface HookDeliveryRow {
  id: number;
  hook_id: number;
  hook_name: string | null;
  event: string;           // warn | over | test
  account_id: number;
  provider_id: string;
  server_name: string | null;
  status: 'delivered' | 'failed';
  response_status: number | null;
  error: string | null;
  created_at: string;
}
