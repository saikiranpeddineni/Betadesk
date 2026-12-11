// API/WebSocket wire types (mirrors backend pydantic models)

export type EngineState = "stopped" | "running" | "halted";
export type Mode = "demo" | "paper" | "live";

export interface MarketStatus {
  is_open: boolean;
  is_premarket?: boolean;
  session_date: string;
  minutes_to_close: number | null;
  next_open: string | null;
  always_open: boolean;
}

export interface RiskStatus {
  hard_halted?: boolean;
  hard_halt_reason?: string;
  manual_kill_switch?: boolean;
  manual_kill_reason?: string;
  risk_appetite?: number;
  risk_appetite_reasons?: string[];
  daily_halted?: boolean; // Deprecated/disabled per user directive
  consecutive_losses?: number;
  cooldown_until?: string | null;
  participation?: ParticipationSummary | null;
  config: RiskConfig;
}

export interface ParticipationRow {
  enabled: boolean;
  signals: number;
  submitted: number;
  filled: number;
  closed: number;
  suppressed: number;
  pnl: number;
  expectancy_r: number | null;
  shadow_n: number;
  shadow_expectancy_r: number | null;
  signals_today: number;
  submitted_today: number;
  sessions_without_trade: number;
  gate_rejections: Record<string, number>;
}

export interface ParticipationSummary {
  strategies: Record<string, ParticipationRow>;
  sessions_seen: number;
  starvation_warnings: string[];
  allocation?: Record<string, unknown>;
}

export interface ShadowSummary {
  open: number;
  suppressed_total: number;
  resolved_by_strategy: Record<string, { n: number; avg_r: number }>;
  recent_suppressed: unknown[];
}

export interface OvernightShadowSummary {
  open_candidates: number;
  scored: number;
  avg_next_open_r: number | null;
  avg_next_day_r: number | null;
  next_open_win_rate: number | null;
  by_strategy: Record<string, { n: number; avg_next_open_r: number | null; avg_next_day_r: number | null }>;
  recent: unknown[];
}

export interface SelfImproveStatus {
  enabled: boolean;
  mode: string;
  auto_promote_allowed: boolean;
  champion: Record<string, unknown>;
  previous_champion: Record<string, unknown> | null;
  shadows: Record<string, unknown>[];
  proposals: Record<string, unknown>[];
  drift: Record<string, unknown> | null;
  retrain_requested: boolean;
  buffered_trades: number;
  total_trades_seen: number;
  trades_since_retune: number;
  last_retune_at: string | null;
  last_optimization: Record<string, unknown> | null;
  events: Record<string, unknown>[];
}

export interface PremarketTradePlan {
  symbol: string;
  price: number;
  gap_pct: number;
  pm_high: number | null;
  pm_low: number | null;
  pm_volume: number;
  pm_vwap: number | null;
  catalyst: string;
  planned_entry: number;
  planned_stop: number;
  planned_target: number;
  planned_shares: number;
  capital_cost: number;
  max_risk_dollars: number;
  thesis: string;
}

export interface PremarketBriefing {
  timestamp: string;
  macro_regime: string;
  spy_gap_pct: number;
  focus_tier_1: PremarketTradePlan[];
  secondary_tier_2: PremarketTradePlan[];
  blacklisted: string[];
  total_allocated_capital: number;
  total_max_risk: number;
}

export interface RiskConfig {
  risk_per_trade_pct: number;
  max_position_pct: number;
  max_open_positions: number;
  max_daily_loss_pct: number;
  max_drawdown_pct: number;
  consecutive_loss_limit: number;
  cooldown_minutes: number;
  strategy_consecutive_loss_limit: number;
  strategy_cooldown_minutes: number;
  symbol_cooldown_minutes: number;
  max_daily_trades: number;
  no_entry_minutes_before_close: number;
  flatten_minutes_before_close: number;
  min_price: number;
  min_avg_dollar_volume: number;
  ml_confidence_threshold: number;
  enable_ai_agent_gate?: boolean;
  gemini_model?: string;
  allow_short_trades?: boolean;
  bot_incubation_minutes?: number;
}

export interface GeminiStatus {
  enabled: boolean;
  model: string;
  has_key: boolean;
  mode: "live_llm" | "local_quant" | "disabled";
}

export interface ModelInfo {
  trained: boolean;
  engine: string;
  trained_at?: string;
  samples?: number;
  validation_auc?: number | null;
  validation_accuracy?: number;
  symbols?: string[];
  training_label_end?: string | null;
  validation_label_end?: string | null;
}

export interface Status {
  state: EngineState;
  mode: Mode;
  provider: string | null;
  broker: string | null;
  market: MarketStatus;
  watchlist: string[];
  pinned_symbols?: string[];
  premarket_briefing?: PremarketBriefing | null;
  risk: RiskStatus;
  model: ModelInfo;
  gemini?: GeminiStatus;
  strategies_enabled?: string[];
  participation?: ParticipationSummary | null;
  shadow?: ShadowSummary | null;
  overnight_shadow?: OvernightShadowSummary | null;
  self_improve?: SelfImproveStatus | null;
  live_trading_enabled: boolean;
  has_alpaca_keys: boolean;
  tick: number;
  last_error: string;
}

export interface Account {
  equity: number;
  cash: number;
  buying_power: number;
  day_pnl: number;
  day_pnl_pct: number;
  drawdown_pct: number;
}

export interface QuoteRow {
  symbol: string;
  price: number;
  change_pct: number;
  gap_pct?: number | null; // vs yesterday's close (scanner definition)
  volume: number;
  regime?: string | null;
  mover?: "gainer" | "loser" | "gap" | null;
}

export interface PositionRow {
  symbol: string;
  qty: number;
  side: string;
  avg_entry_price: number;
  market_price: number;
  market_value: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
  stop_loss: number | null;
  take_profit: number | null;
  strategy: string;
  opened_at: string;
}

export interface OrderRow {
  id: string;
  symbol: string;
  side: "buy" | "sell";
  qty: number;
  order_type: "market" | "limit";
  limit_price: number | null;
  status: string;
  filled_qty: number;
  filled_avg_price: number | null;
  stop_loss: number | null;
  take_profit: number | null;
  strategy: string;
  reason: string;
  submitted_at: string;
  filled_at: string | null;
  ai_verdict?: string | null;
  ai_confidence?: number | null;
  ai_reason?: string | null;
}

export interface TradeRow {
  id: string;
  symbol: string;
  side: string;
  qty: number;
  entry_price: number;
  exit_price: number;
  entry_at: string;
  exit_at: string;
  pnl: number;
  pnl_pct: number;
  r_multiple: number | null;
  strategy: string;
  exit_reason: string;
}

export interface LogRow {
  ts: string;
  level: string;
  source: string;
  message: string;
}

export interface Insight {
  id: string;
  ts: string;
  kind: string;
  title: string;
  detail: string;
  symbol?: string | null;
  severity: "info" | "success" | "warning" | "danger" | "error";
}

export interface Bar {
  t: number;
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
}

export interface SessionStats {
  total_trades: number;
  wins: number;
  losses: number;
  win_rate: number;
  gross_profit: number;
  gross_loss: number;
  profit_factor: number | null;
  realized_pnl: number;
  day_realized_pnl: number;
  avg_win: number;
  avg_loss: number;
  day_trades_today: number;
}

export interface Metrics {
  stats: SessionStats | Record<string, never>;
  metrics: Record<string, number | null>;
  equity_curve: [string, number][];
}

export interface StrategyInfo {
  name: string;
  description: string;
  enabled: boolean;
  params: Record<string, number | string | boolean>;
}

export interface BacktestSummary {
  id: string;
  created_at: string;
  symbols: string[];
  days: number;
  total_return_pct: number | null;
  max_drawdown_pct: number | null;
  total_trades: number | null;
  win_rate: number | null;
}

export interface BacktestResult {
  id: string;
  created_at: string;
  params: Record<string, unknown>;
  metrics: Record<string, number | null>;
  equity_curve: [string, number][];
  trades: TradeRow[];
  bars_processed: number;
  model_info?: ModelInfo & Record<string, unknown>;
  warnings: string[];
}

export type WsMessage =
  | { type: "bootstrap"; data: Bootstrap }
  | { type: "status"; data: Status }
  | { type: "account"; data: Account }
  | { type: "quotes"; data: QuoteRow[] }
  | { type: "positions"; data: PositionRow[] }
  | { type: "orders"; data: OrderRow[] }
  | { type: "trade"; data: TradeRow }
  | { type: "log"; data: LogRow }
  | { type: "insight"; data: Insight }
  | { type: "bar"; data: { symbol: string; bar: Bar } }
  | { type: "metrics"; data: Metrics }
  | { type: "premarket_briefing"; data: PremarketBriefing }
  | { type: "backtest_progress"; data: { progress: number; error?: string } };

export interface Bootstrap {
  status: Status;
  quotes: QuoteRow[];
  orders: OrderRow[];
  insights: Insight[];
  logs: LogRow[];
  metrics: Metrics;
  positions?: PositionRow[];
  account?: Account;
}
