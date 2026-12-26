import * as cheerio from "cheerio";
import { decodeStringFields } from "../html-entities";
import type { CaseData } from "./db";

// Regular agents live on wifibizz.com (the admin portal admin.wifibizz.com only
// accepts superadmin accounts, so per-user login there fails for normal agents).
const DEFAULT_BASE_URL = "https://wifibizz.com";

function getBaseUrl(): string {
  return process.env.WIFIBIZZ_BASE_URL || DEFAULT_BASE_URL;
}

interface LoginSession {
  cookies: string;
}

// ── Portal requests: one retry on a timeout, and a readable error ──
//
// A bare AbortSignal.timeout error reads "The operation was aborted due to
// timeout", which names neither the site nor the step. The portal is sometimes
// slow for a moment, so a timed-out request is tried once more before the crawl
// gives up, and the final error says which step WifiBizz did not answer.

function isTimeout(err: unknown): boolean {
  return err instanceof Error && (err.name === "TimeoutError" || err.name === "AbortError");
}

export async function portalFetch(
  step: string,
  url: string,
  init: RequestInit,
  timeoutMs: number,
  attempts = 2,
): Promise<Response> {
  for (let i = 1; ; i++) {
    try {
      return await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
    } catch (err) {
      if (!isTimeout(err)) throw err;
      console.warn(`WifiBizz timed out (${step}), attempt ${i} of ${attempts}, ${timeoutMs / 1000}s`);
      if (i >= attempts) {
        throw new Error(
          `WifiBizz did not answer in time while ${step} (${attempts} tries, ${timeoutMs / 1000}s each). The WifiBizz site may be slow or down. Try again in a few minutes.`,
        );
      }
    }
  }
}

// ── Step 1: Extract CSRF token from login page ──

async function getCsrfToken(baseUrl: string): Promise<{ token: string; cookies: string }> {
  const res = await portalFetch("opening the login page", `${baseUrl}/login`, {
    redirect: "manual",
    headers: {
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    },
  }, 30000);

  const html = await res.text();
  const $ = cheerio.load(html);
  const token = $('input[name="_token"]').val();

  if (!token || typeof token !== "string") {
    throw new Error("Failed to extract CSRF token from login page");
  }

  const setCookies = res.headers.getSetCookie?.() ?? [];
  const cookieString = setCookies.map((c) => c.split(";")[0]).join("; ");

  return { token, cookies: cookieString };
}

// ── Step 2: Login with credentials ──

async function login(
  baseUrl: string,
  email: string,
  password: string
): Promise<LoginSession> {
  const { token, cookies: initialCookies } = await getCsrfToken(baseUrl);

  const body = new URLSearchParams({
    _token: token,
    email,
    password,
  });

  const res = await portalFetch("logging in", `${baseUrl}/login`, {
    method: "POST",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded",
      Cookie: initialCookies,
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
      Referer: `${baseUrl}/login`,
    },
    body: body.toString(),
    redirect: "manual",
  }, 30000);

  const setCookies = res.headers.getSetCookie?.() ?? [];
  const newCookies = setCookies.map((c) => c.split(";")[0]);

  // Merge initial cookies with new ones (new ones override)
  const cookieMap = new Map<string, string>();
  for (const c of initialCookies.split("; ")) {
    const [key, ...rest] = c.split("=");
    if (key) cookieMap.set(key, rest.join("="));
  }
  for (const c of newCookies) {
    const [key, ...rest] = c.split("=");
    if (key) cookieMap.set(key, rest.join("="));
  }

  const mergedCookies = Array.from(cookieMap.entries())
    .map(([k, v]) => `${k}=${v}`)
    .join("; ");

  // Check if login succeeded (redirect to dashboard, not back to login)
  const location = res.headers.get("location") || "";
  if (location.includes("/login")) {
    throw new Error("Login failed — invalid credentials");
  }

  return { cookies: mergedCookies };
}

// ── Step 2b: Who is logged in ──

/**
 * The logged-in agent as "NAME (STAFF ID)", from the page header
 * "Welcome, NAME - STAFFID". An account with no staff ID gives only the name.
 */
export function parsePortalAgent(html: string): string | null {
  const $ = cheerio.load(html);
  const header = $("span")
    .toArray()
    .map((el) => $(el).text().replace(/\s+/g, " ").trim())
    .find((text) => text.startsWith("Welcome, "));
  const who = header?.slice("Welcome, ".length).trim();
  if (!who) return null;
  // A staff ID always has a digit. Without this check, "ABC - TRADING" loses part of the name.
  const parts = who.match(/^(.+?) - ([A-Z0-9]*\d[A-Z0-9]*)$/i);
  return parts ? `${parts[1]} (${parts[2]})` : who;
}

/** Best effort: a label must never stop a crawl. */
async function fetchPortalAgent(baseUrl: string, session: LoginSession): Promise<string | null> {
  try {
    const res = await fetch(`${baseUrl}/dashboard`, {
      headers: {
        Cookie: session.cookies,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
      },
      signal: AbortSignal.timeout(30000),
    });
    const agent = res.ok ? parsePortalAgent(await res.text()) : null;
    if (!agent) console.warn(`WifiBizz dashboard (${res.status}) has no agent name in its header`);
    return agent;
  } catch (err) {
    console.warn("WifiBizz agent name not read:", err instanceof Error ? err.message : err);
    return null;
  }
}

// ── Step 3: Query DataTables API ──

interface DataTablesResponse {
  draw: number;
  recordsTotal: number;
  recordsFiltered: number;
  data: Record<string, unknown>[];
}

// Parse the portal's "YYYY-MM-DD HH:MM:SS" timestamp; null if unparseable.
function parseCreatedAt(s: string | undefined): Date | null {
  if (!s) return null;
  const d = new Date(s.replace(" ", "T"));
  return isNaN(d.getTime()) ? null : d;
}

// The portal has NO server-side date filter and this account can see the whole
// platform (home_fibre alone reports ~88k records), so a window is reached by
// paging NEWEST-FIRST (created_at DESC) and stopping once we page past `from`.
//
// PAGE SIZE IS THE BIG LEVER. Measured against the live portal 2026-09-11:
// length=100 -> 54.0 ms/row, 500 -> 7.8, 1000 -> 6.4, 2000 -> 5.1, 5000 -> 4.2.
// At 100 a 12-month window needed ~425 requests (~12 min) and could never finish
// inside the platform time cap. 1000 is the sweet spot: ~8x cheaper per row while
// keeping a response ~3 MB, so memory and the 30 s per-request timeout stay safe.
export const CRAWL_PAGE_LENGTH = 1000;

// Each module is its own endpoint on wifibizz.com (/applications?module=…) and they
// return disjoint sets, so all three are swept in order.
export const CRAWL_MODULES = ["home_fibre", "biz_fibre", "4g"] as const;

// Runaway guard: a bad cutoff must never page the entire platform.
const MAX_ROWS_PER_MODULE = 200_000;

/** Where a crawl pass stopped, so the next pass resumes instead of re-paging. */
export interface CrawlCursor {
  moduleIndex: number;
  start: number;
}

async function fetchPage(
  baseUrl: string,
  session: LoginSession,
  module: string,
  start: number
): Promise<Record<string, unknown>[]> {
  const params = new URLSearchParams({
    draw: "1",
    start: start.toString(),
    length: CRAWL_PAGE_LENGTH.toString(),
    "columns[0][data]": "created_at",
    "columns[0][name]": "created_at",
    "columns[0][orderable]": "true",
    "order[0][column]": "0",
    "order[0][dir]": "desc",
    module, // required on wifibizz.com — /applications 404s without it
  });

  const res = await portalFetch(`fetching ${module} cases`, `${baseUrl}/applications?${params.toString()}`, {
    headers: {
      Cookie: session.cookies,
      "X-Requested-With": "XMLHttpRequest",
      Accept: "application/json",
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
      Referer: `${baseUrl}/applications`,
    },
  }, 60000);

  if (!res.ok) {
    throw new Error(`DataTables API returned ${res.status}: ${res.statusText}`);
  }

  const json = (await res.json()) as DataTablesResponse;
  return json.data || [];
}

// ── Step 3b: Fetch case detail page for address ──
// Exported for lazy, on-demand use at bill-generation time — the crawl no longer
// fetches addresses inline (too many detail pages for a month of platform data).

export interface CaseDetailFields {
  address: string;
  companyName: string;
  companyReg: string;
  /** Customer-tab Name / Full Name (as per ID) — the director, not the company. */
  customerName: string;
}

function normalizeDetailLabel(raw: string): string {
  return raw.replace(/\s+/g, " ").trim().replace(/\s*\*$/, "").replace(/\.$/, "");
}

/**
 * The portal's own "nothing here" marker. Agents leave a bare dash in the Name
 * field (observed on 4 of 6 business cases in one live sweep), and storing that
 * as a director's name would print a dash on anything that uses it.
 */
function realValue(raw: string): string {
  const v = raw.replace(/\s+/g, " ").trim();
  return /^[-–—]+$/.test(v) ? "" : v;
}

// The page also carries the address in parts (Unit No, Building Name, Street
// Name, Postcode, City, State …). Some cases leave the combined "Address" blank
// but fill the parts, so the address is rebuilt from them, in page order.
// ponytail: label-name heuristic; if a case still comes back blank, the warning
// below lists the page's labels so the missing one can be added here.
const ADDRESS_PART_LABEL =
  /^(unit|house|lot|floor|level|block|building|street|road|jalan|section|taman|area|postcode|post code|city|town|state)\b/i;

/** Label → value pairs from a WifiBizz case view or edit page, in page order. */
export function detailLabelPairs(html: string): [string, string][] {
  const $ = cheerio.load(html);
  const pairs: [string, string][] = [];
  $("label").each((_, el) => {
    const $label = $(el);
    // Usually the value is the label's sibling; on some layouts the label sits
    // alone in its own column and the value is in the next column.
    let $value = $label.next();
    if (!$value.length && !$label.parent().next().find("label").length) $value = $label.parent().next();
    const raw = $value.is("input, textarea") ? String($value.val() ?? "") : $value.text();
    pairs.push([normalizeDetailLabel($label.text()), realValue(raw)]);
  });
  return pairs;
}

/** Label/value pairs from a WifiBizz case view or edit page. */
export function parseCaseDetailFields(html: string): CaseDetailFields {
  const out: CaseDetailFields = { address: "", companyName: "", companyReg: "", customerName: "" };
  const parts: string[] = [];
  for (const [label, value] of detailLabelPairs(html)) {
    if (!value) continue;
    if (label === "Address" || label === "Installation Address") out.address = value;
    else if (label === "Company Name") out.companyName = value;
    else if (label === "Company Registration No") out.companyReg = value;
    else if (label === "Name" || label === "Full Name (as per ID)") out.customerName = value;
    else if (ADDRESS_PART_LABEL.test(label) && !parts.includes(value)) parts.push(value);
  }
  if (!out.address) out.address = parts.join(" ");
  return out;
}

export async function fetchCaseAddress(
  baseUrl: string,
  session: LoginSession,
  caseId: number,
  module: string = "home_fibre"
): Promise<string> {
  const fields = await fetchCaseDetail(baseUrl, session, caseId, module);
  return fields.address;
}

/**
 * A page that is actually a case detail page. An expired session does not return
 * an error status — the portal redirects to /login and fetch follows it to a 200
 * — so a status check alone would read the login form as "a case with no name"
 * and mark it done for ever.
 */
function isCaseDetailPage(html: string): boolean {
  return /<label[^>]*>\s*(Address|Name|Full Name \(as per ID\)|Company Name)\s*\*?\s*<\/label>/i.test(html);
}

/** Throws unless the portal genuinely returned this case's page. */
async function fetchCaseDetail(
  baseUrl: string,
  session: LoginSession,
  caseId: number,
  module: string = "home_fibre",
): Promise<CaseDetailFields> {
  const res = await fetch(`${baseUrl}/applications/${caseId}?module=${module}`, {
    headers: {
      Cookie: session.cookies,
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    },
    signal: AbortSignal.timeout(30000),
  });

  // A failure must not come back as empty fields: the detail stage records an
  // empty director as "read, and the portal has no name", which is final.
  if (!res.ok) throw new Error(`case detail ${caseId} returned ${res.status}`);
  const html = await res.text();
  if (!isCaseDetailPage(html)) throw new Error(`case detail ${caseId} is not a case page`);
  const fields = parseCaseDetailFields(html);
  if (!fields.address) {
    const labels = detailLabelPairs(html).map(([l, v]) => `${l}=${v ? "set" : "blank"}`).join(", ");
    console.warn(`application ${caseId} (${module}) has no address; page labels: ${labels.slice(0, 1500)}`);
  }
  return fields;
}

// ── Step 3c: The business-details stage ──
//
// Two of the seven fields a business case needs are not in the list row at any
// key — the Customer-tab Name (the list's `customer_name` is the COMPANY(REG)
// string, never the person) and the installation address (`application_detail`
// carries none either). Both cost one detail-page request per case.
//
// They are fetched in a STAGE OF THEIR OWN after the list sweep, not inside it.
// The first version fetched them inside each 1,000-row list page, which held the
// whole page's save hostage to ~1,000 requests: on production a pass spent its
// budget after 336 of them, saved the other 664 without detail, and moved past
// them. Here each small batch is saved the moment it lands, and the stage keeps
// the crawl going across passes until nothing is left.

const DETAIL_CONCURRENCY = 6;
/** How many cases to ask the source for at a time. */
const DETAIL_FETCH_SIZE = 30;

/** The cursor position of the business-details stage: after every module. */
export const DETAIL_STAGE = CRAWL_MODULES.length;

/** A business case, by the module its own portal URL names. */
export function isBizFibreCase(c: Pick<CaseData, "case_url">): boolean {
  return /[?&]module=biz_fibre\b/i.test(c.case_url || "");
}

function caseDetailRef(caseUrl: string): { id: number; module: string } | null {
  const m = caseUrl?.match(/\/applications\/(\d+)(?:\/edit)?\?module=([a-z0-9_]+)/i);
  return m ? { id: Number(m[1]), module: m[2] } : null;
}

/** What one detail page yielded, ready to save. */
export interface CaseDetailRow {
  case_no: string;
  full_address: string;
  /** "" = the page was read and the portal has no name there. Never null. */
  director_name: string;
  company_name: string;
  company_reg: string;
}

/**
 * Where the business-details stage gets its work and puts its results. Supplied
 * by the caller so this module stays database-free.
 */
export interface DetailSource {
  /**
   * Business cases in [from, to] whose detail page has never been read, in a
   * stable order, skipping the first `skip` (cases that failed earlier and are
   * still unread). `remaining` counts every unread case, skipped ones included.
   */
  next(q: { from: Date; to: Date | null; skip: number; limit: number }): Promise<{
    items: { case_no: string; case_url: string }[];
    remaining: number;
  }>;
  /** Persist one batch. Called per batch so a cut-off pass loses seconds, not a page. */
  save(rows: CaseDetailRow[]): Promise<void>;
}

/**
 * Run the stage until nothing is left or the deadline passes.
 *
 * `skip` is the resume position AND the failure count: a case whose page could
 * not be read stays unread, so it would otherwise come back first on the next
 * ask and the stage would loop on it. Counting failures and skipping that many
 * steps past them — they sit at the front, since everything read before them
 * dropped out of the set.
 */
async function runDetailStage(
  baseUrl: string,
  session: LoginSession,
  source: DetailSource,
  window: { from: Date; to: Date | null },
  startSkip: number,
  deadline: number,
  report: (done: number, remaining: number) => void,
): Promise<{ complete: boolean; skip: number; done: number }> {
  let skip = startSkip;
  let done = 0;

  for (;;) {
    if (Date.now() >= deadline) return { complete: false, skip, done };

    const { items, remaining } = await source.next({ ...window, skip, limit: DETAIL_FETCH_SIZE });
    if (items.length === 0) return { complete: true, skip, done };
    report(done, remaining);
    let readThisAsk = 0;

    for (let i = 0; i < items.length; i += DETAIL_CONCURRENCY) {
      if (Date.now() >= deadline) return { complete: false, skip, done };

      const batch = items.slice(i, i + DETAIL_CONCURRENCY);
      const rows: CaseDetailRow[] = [];
      await Promise.all(
        batch.map(async (it) => {
          const ref = caseDetailRef(it.case_url);
          if (!ref) return;
          try {
            const f = await fetchCaseDetail(baseUrl, session, ref.id, ref.module);
            rows.push({
              case_no: it.case_no,
              full_address: f.address,
              director_name: f.customerName,
              company_name: f.companyName,
              company_reg: f.companyReg,
            });
          } catch {
            // left unread; counted into `skip` below so it is not asked for again
          }
        }),
      );

      if (rows.length > 0) await source.save(rows);
      skip += batch.length - rows.length;
      done += rows.length;
      readThisAsk += rows.length;
      report(done, Math.max(0, remaining - readThisAsk));
    }
  }
}

// ── Step 4: Extract all cases ──

export function extractCases(records: Record<string, unknown>[], baseUrl: string): CaseData[] {
  return records.map((r) => {
    const appItem = (r.application_item as Record<string, unknown>) || {};
    const appDetail = (r.application_detail as Record<string, unknown>) || {};

    const agentName = (r.agent_name as string) || "";
    const staffId = (r.agent_staff_id as string) || "";
    const agent = staffId ? `${agentName} (${staffId})` : agentName;

    // prefix_with_no contains HTML like:
    // <a href="/applications/162724?module=home_fibre&amp;application_no=202621915">202621915</a>
    const rawCaseNo = (r.prefix_with_no as string) || "";
    const caseNo = rawCaseNo.replace(/<[^>]*>/g, "").trim();

    // Extract href from the anchor tag, decode HTML entities
    const hrefMatch = rawCaseNo.match(/href="([^"]+)"/);
    let caseUrl = hrefMatch
      ? `${baseUrl}${hrefMatch[1].replace(/&amp;/g, "&")}`
      : "";

    // Fallback: build URL from record id + module if href extraction failed
    if (!caseUrl && r.id) {
      const moduleName = (r.operator_type as string) || "home_fibre";
      caseUrl = `${baseUrl}/applications/${r.id}?module=${moduleName}${caseNo ? `&application_no=${caseNo}` : ""}`;
    }

    // status contains HTML like <span class="badge badge-success">Activated</span>
    const rawStatus = (r.status as string) || "";
    const statusText = cheerio.load(rawStatus).root().text().trim() || rawStatus.replace(/<[^>]*>/g, "").trim();

    // The list API HTML-escapes its text (`TV 55&quot;`, `YA&#039;ASAK`).
    // Store the real characters, so every document prints them.
    return decodeStringFields({
      case_no: caseNo,
      case_url: caseUrl,
      full_name: (r.customer_name as string) || "",
      full_address: "",
      mobile: (r.customer_full_mobile_no as string) || "",
      email: (r.customer_email as string) || "",
      id_no: (r.customer_id_no as string) || "",
      // The list row has carried these three all along — they were simply never
      // read, which is why company + BRN were being re-derived by splitting
      // `full_name` on its trailing bracket (and failing whenever the portal
      // nests the old registration number inside the new one).
      id_type: (r.customer_id_type as string) || "",
      company_name: (r.company_name as string) || "",
      company_reg: (r.company_reg as string) || "",
      // Not in the list row at any key — the Customer-tab Name comes from the
      // detail page. NULL means "no detail page has been read for this case yet",
      // which is what makes a legacy row (address lazily filled, director never
      // fetched) still ask for one. An empty string means the opposite: the page
      // WAS read and the portal had no name, so it must not be asked again.
      director_name: null,
      provider: (r.operator_name as string) || "",
      package: (appItem.item_name as string) || (r.package as string) || "",
      order_no: (appDetail.order_no as string) || (r.order_no as string) || "",
      agent,
      agent_remark: (r.agent_remark as string) || "",
      status: statusText,
      case_created_at: (r.created_at as string) || "",
    });
  });
}

// ── Public API ──

/**
 * Test WifiBizz credentials by attempting login only (no crawling).
 * Returns the logged-in agent's label if login succeeds, throws on failure.
 */
export async function testConnection(
  email: string,
  password: string
): Promise<{ success: true; agent: string | null }> {
  const baseUrl = getBaseUrl();
  const session = await login(baseUrl, email, password);
  return { success: true, agent: await fetchPortalAgent(baseUrl, session) };
}

export interface CrawlResult {
  total: number;
  saved: number;
  timestamp: string;
}

export interface CrawlProgress {
  step: string;
  current: number;
  total: number;
  percent: number;
}

export interface CrawlOptions {
  dateFrom?: string; // YYYY-MM-DD
  dateTo?: string;   // YYYY-MM-DD
  /** Resume point from a previous pass. Omit to start at the newest row. */
  cursor?: CrawlCursor | null;
  /** Date.now() value after which the pass stops cleanly and returns a cursor. */
  deadline?: number;
  /** Rows already saved by earlier passes — progress reporting only. */
  fetchedSoFar?: number;
  /** Persist each page as it arrives instead of buffering the whole window. */
  onBatch?: (cases: CaseData[]) => Promise<void>;
  /**
   * Source for the business-details stage (director name + address, one detail
   * page per business case). Omit to skip the stage — the local CLI does.
   */
  details?: DetailSource;
  /** Receives the logged-in agent's label, once, on the first pass. */
  onAgent?: (agent: string) => Promise<void>;
}

export interface CrawlOutcome {
  /** Only populated when no `onBatch` sink was supplied. */
  cases: CaseData[];
  fetched: number;
  complete: boolean;
  nextCursor: CrawlCursor | null;
  oldestSeen: string | null;
}

export async function crawl(
  email: string,
  password: string,
  onProgress?: (progress: CrawlProgress) => void,
  options?: CrawlOptions
): Promise<CrawlOutcome> {
  const baseUrl = getBaseUrl();

  onProgress?.({ step: "Logging in to WifiBizz...", current: 0, total: 0, percent: 5 });
  const session = await login(baseUrl, email, password);

  if (options?.onAgent && !options.cursor) {
    const agent = await fetchPortalAgent(baseUrl, session);
    if (agent) await options.onAgent(agent);
  }

  // Default window = the last 1 month; the crawl page's From/To override it.
  const now = new Date();
  const from = options?.dateFrom
    ? new Date(options.dateFrom + "T00:00:00")
    : new Date(now.getFullYear(), now.getMonth() - 1, now.getDate());
  const to = options?.dateTo ? new Date(options.dateTo + "T23:59:59") : null;

  const deadline = options?.deadline ?? Infinity;
  const onBatch = options?.onBatch;
  const details = options?.details;
  const startCursor: CrawlCursor = options?.cursor ?? { moduleIndex: 0, start: 0 };
  const alreadyFetched = options?.fetchedSoFar ?? 0;

  // Only buffered when there is no sink to stream into (the local CLI script).
  const collected: CaseData[] = [];
  let fetched = 0;
  let oldestSeen: string | null = null;

  const emit = (step: string) =>
    onProgress?.({
      step,
      current: alreadyFetched + fetched,
      total: 0,
      percent: Math.min(90, 15 + Math.floor((alreadyFetched + fetched) / 500)),
    });

  for (let mi = startCursor.moduleIndex; mi < CRAWL_MODULES.length; mi++) {
    const mod = CRAWL_MODULES[mi];
    let start = mi === startCursor.moduleIndex ? startCursor.start : 0;
    emit(`Fetching ${mod}…`);

    for (;;) {
      if (start >= MAX_ROWS_PER_MODULE) break;

      const rows = await fetchPage(baseUrl, session, mod, start);
      if (rows.length === 0) break;

      // Rows are newest-first, so the first row older than `from` ends this module.
      let reachedCutoff = false;
      const keep: Record<string, unknown>[] = [];
      for (const r of rows) {
        const ca = parseCreatedAt(r.created_at as string);
        if (from && ca && ca < from) {
          reachedCutoff = true;
          break;
        }
        if (to && ca && ca > to) continue; // newer than the window end — skip
        keep.push(r);
        if (r.created_at) oldestSeen = r.created_at as string;
      }

      const cases = extractCases(keep, baseUrl);
      fetched += cases.length;

      // PERSIST AS WE GO. Buffering the whole window and saving at the end is what
      // made a timeout throw away 100% of the work — and 42k rows in memory is its
      // own problem. Whatever this pass fetched is already saved before it returns.
      if (onBatch) await onBatch(cases);
      else collected.push(...cases);

      start += rows.length;
      emit(`Fetching ${mod}… ${alreadyFetched + fetched} found`);

      if (reachedCutoff) break;

      // Out of time: hand back exactly where to resume. The next pass picks up at
      // this module/offset rather than re-paging from the top.
      if (Date.now() >= deadline) {
        return {
          cases: collected,
          fetched,
          complete: false,
          nextCursor: { moduleIndex: mi, start },
          oldestSeen,
        };
      }
    }
  }

  // Business details: director + address, which the list row cannot supply.
  // Resumes at its own cursor position, where `start` is the stage's skip count.
  if (details) {
    const skip = startCursor.moduleIndex === DETAIL_STAGE ? startCursor.start : 0;
    const stage = await runDetailStage(
      baseUrl, session, details, { from, to }, skip, deadline,
      (done, remaining) =>
        onProgress?.({
          step: `Fetching business details… ${done.toLocaleString()} read, ${remaining.toLocaleString()} left`,
          current: alreadyFetched + fetched,
          total: 0,
          percent: 92,
        }),
    );
    if (!stage.complete) {
      return {
        cases: collected,
        fetched,
        complete: false,
        nextCursor: { moduleIndex: DETAIL_STAGE, start: stage.skip },
        oldestSeen,
      };
    }
  }

  emit("Complete");
  return { cases: collected, fetched, complete: true, nextCursor: null, oldestSeen };
}

// ── Lazy address fill (bill-time) ──
// The crawl stores cases list-only (no address). When a bill is generated for a
// case that has no stored address, resolve it on demand: log in once with the
// shared crawl account and pull each case's detail-page address. The portal case
// id + module are parsed from the stored `case_url`
// (…/applications/<id>?module=<operator_type>). Best-effort — a case that can't be
// resolved is simply omitted from the result. Returns { case_no: address }.
export async function fetchCaseDetailsForCases(
  email: string,
  password: string,
  items: { caseNo: string; caseUrl: string }[],
): Promise<Record<string, CaseDetailFields>> {
  const out: Record<string, CaseDetailFields> = {};
  if (items.length === 0) return out;

  const baseUrl = getBaseUrl();
  const session = await login(baseUrl, email, password);

  const CONCURRENCY = 6;
  for (let i = 0; i < items.length; i += CONCURRENCY) {
    const batch = items.slice(i, i + CONCURRENCY);
    await Promise.all(
      batch.map(async (it) => {
        const m = it.caseUrl?.match(/\/applications\/(\d+)(?:\/edit)?\?module=([a-z0-9_]+)/i);
        if (!m) {
          console.warn(`case detail ${it.caseNo}: unusable case_url ${JSON.stringify(it.caseUrl)}`);
          return;
        }
        try {
          const fields = await fetchCaseDetail(baseUrl, session, Number(m[1]), m[2]);
          if (!fields.address) console.warn(`case detail ${it.caseNo} (application ${m[1]}): portal page has no address`);
          if (fields.address || fields.companyReg || fields.customerName || fields.companyName) {
            out[it.caseNo] = fields;
          }
        } catch (err) {
          // best-effort — leave this case unresolved, but say why
          console.warn(`case detail ${it.caseNo} failed:`, err instanceof Error ? err.message : err);
        }
      })
    );
  }
  return out;
}

export async function fetchAddressesForCases(
  email: string,
  password: string,
  items: { caseNo: string; caseUrl: string }[]
): Promise<Record<string, string>> {
  const details = await fetchCaseDetailsForCases(email, password, items);
  const out: Record<string, string> = {};
  for (const [caseNo, fields] of Object.entries(details)) {
    if (fields.address.trim()) out[caseNo] = fields.address.trim();
  }
  return out;
}
