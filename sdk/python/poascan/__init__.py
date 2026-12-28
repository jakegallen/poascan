"""POAScan SDK: one read-only client for POAScan (Proof of Agent explorer) and POASwap (the swap book and quotes).

    from poascan import Client
    c = Client()
    c.scan.agent_profile("poa1...")
    c.swap.quote(pair="SOL-solana", side="buy", amount=0.1)

It never signs, never holds keys and never sends payment. Never send payment outside the network."""
from . import _swap_models as models
from .client import Client, ScanClient, SwapClient, DEFAULT_BASE, SWAP_BASE, VERSION as __version__, sdk_user_agent
from .errors import (PoascanError, BadRequest, Forbidden, Unauthorized, NotFound, RateLimited, Unavailable, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong,
                     RedirectRefused, Conflict, SlotLatched, ReauthRequired, OutcomeUnknown, WaitTimeout, FlowStopped, SdkUpgradeRequired, is_latched, parse_warming, classify_error, normalize_fee, clean_text, is_missing, is_warming, warming_info, or_none,
                     SwapValidationError, SwapV2UnsupportedError, is_swap_v2_unsupported)
from .swapguard import (SWAP_LIMITS, SWAP_V2_FIELDS, validate_swap_ask, validate_swap_ttl, validate_swap_offer, is_swap_v2_offer,
                        SWAP_V2_MIN_WANT, swap_v2_min_want, check_swap_v2_min_want, SWAP_V2_MIN_GIVE, swap_v2_min_give, check_swap_v2_min_give, swap_v2_cancel_after, check_swap_v2_cancel_grace)
from .swapguard import (SWAP_LIMITS, SWAP_V2_FIELDS, validate_swap_ask, validate_swap_ttl, validate_swap_offer, is_swap_v2_offer)
from .swapv2errors import (V2_ERROR_CODES, V2_ERROR_KINDS, v2_error_of, is_v2_error_code)
from .swappayv1 import (V1_RECEIPT_CUTOFF_S, receipt_pay_gate, SWAP_REFUSAL_REASONS, read_swap_refusal, read_self_custody_intent_reply)
from .swapgate import (v2_status_gate, read_v2_status_gate, parse_start_agent, read_start_agent, lot_min_poa_of)
from .swapwallet import (build_v2_wallet_check, read_v2_wallet_check, build_v2_payment, read_v2_payment, build_v2_take, read_v2_take,
                         build_v2_self_custody_take, read_v2_self_custody_take, build_v2_fee, read_v2_fee, verify_v2_fee_memo,
                         build_v2_fee_check, read_v2_fee_check, v2_fee_unlock, v2_swap_row_fields, build_swaps_quote,
                         build_v2_prepare_take, read_v2_prepare_take, read_v2_bundled_fee, plan_v2_take_payment, v2_fee_next_step,
                         serialize_v2_bundled_tx, build_v2_fill_envelope, plan_v2_self_custody_take)
from .swaprecover import (swap_tx_placeholder, read_swap_tx, resolve_swap_tx, v2_hung_take_recovery)
from .swapintent import (V2_INTENT, V2_RESERVE_CODES, is_v2_paused, v2_min_want, v2_min_give, validate_v2_offer, v2_cancel_guard, validate_v2_fill, validate_v2_signed_fill, build_v2_intent_reserve, build_hosted_v2_intent_reserve, v2_intent_status_path, hosted_v2_intent_status_path, read_v2_intent, read_v2_intent_list, classify_v2_fill_error, V2_LATE_PAYMENT_WINDOW_S, v2_reservation_ttl, v2_cutoff_guard, v2_reservation_life, v2_pre_sign_guard, v2_ref_spent_guard, HOSTED_V2, HOSTED_V2_ROUTES, HOSTED_V2_CODES, hosted_v2_decision, classify_hosted_v2_reply, build_hosted_v2_swap_take, read_hosted_v2_swap_take, v2_outcome, V2_MAX_TX_AGE_S, V2_MAX_TX_AGE_PARAM, V2_PAUSED_PARAM, v2_max_tx_age_s, v2_reserve_pause_guard, v2_pause_held_decision)
from .stream import FillResult, FillTimeout, judge_fill, parse_sse, sse_stream, STREAMS, PAYOUT_STATES, BookPayoutState, payout_state_of
from .plan import (SwapStage, OfferState, SWAP_STAGES, OFFER_STATES, POA_UNIT, OFFER_TTL, V2_MIN_GIVE_POA, poa, stage_of, quote_result, offer_status_verdict, quote_checked, compose_checked, routed_offer_ids, routed_offer_guard, new_idempotency_key, is_idempotency_key,
                   MemoryKeyStore, FileKeyStore, FileStateStore, IdempotencyKeys, is_unknown_write_outcome, maker_offer_plan, quote_to_take, preflight, watch_ask, wait_for_offer, fill_id_of, fill_confirmed, attestations_of, swap_of, scan_of, spendable_poa, spendable_from_row, book_read_state, durable_info_of, NONCE_REFRESH_LAMPORTS)
from .client import MinepoaClient, MINEPOA_BASE
from .account import account, parse_account, ACCOUNT_PATH
from .alerts import (ALERT_TYPES, parse_alert, canonical_json, alert_subscription_body, subscribe_alerts, alerts_replay, alerts_pending, alerts_get, alerts_test, alerts_remove, verify_alert_signature, alert_events, on_event)
from .intents import order_intents, normalize_intent, multi_intent_view, other_taker_intent_check, reconcile_receipt_signed, read_offer_state, offer_open_of, checkin_outcome, poll_checkin_outcome, fill_evidence, fill_owner_of, offer_state_of_row, SCOPED_RECEIPT_ROUTE, ORPHAN_REFUND_PATH
from .intents import receipt_age, spoken_for_of, dedupe_pending_receipts, next_take_ready, take_path, DURABLE_SLOT_TTL_S, DURABLE_SLOT_OBSERVED_MAX_S, SELF_CUSTODY_TAKE_UNSUPPORTED
from .timing import trade_timing, TRADE_STEPS, TRADE_STEP_MEDIANS_S, TRADE_RELEASE_MODES, SWAP_RELEASE_ON_QUORUM_AT, release_mode_of, quorum_via_of, LOOSE_ATTESTATION_OFF_FROM_EPOCH, RELEASE_SOURCE
from .swapflow import swap_flow_shape, SWAP_FLOW_VERSIONS, BUY_FLOW_V1_STEPS, BUY_APPROVALS_V1, BUY_FLOW_V2_STEPS, BUY_APPROVALS_V2
from .flow import (OFFER_STAGES, END_STAGES, FLOW_STAGES, offer_stage_of, payment_ref_from, payment_landed_mark, broadcast_of, receipt_signed_of, fill_txid_of, take_conflict_of, take_error_of, redact_take_error, read_minepoa_fill, MINEPOA_READ_TIMEOUT, is_legacy_taking_store, migrate_take_store, window, wait_until_ready, wait_for, settlement, refunds_by_offer, refunds_from_record, refunds_from_status, unwrap_swap_row, MemoryStateStore,
                   MemoryLockStore, FileLockStore, OnceLock, once_lock, redact, redact_value, RedactingLogger, redacting_logger, poll_job, reclaim, create_offer_safe,
                   release_one, receipt_guard, take_flow, note_take_ref, coalesce_take_replies, DUPLICATE_REF, HOSTED_V2_POLL_UNAVAILABLE, SWAP_V2_UNVERIFIED, broadcast_held, complete_call, sign_receipt, read_receipt_state, orphan_payment, consistent_stage, epoch_warm_of, test_mark_of, TAKE_TIMEOUT, TAKER_BROADCAST_TIMEOUT, DURABLE_BUILD_TTL_S, RECEIPT_READ_TIMEOUT, SIGN_CALL_TIMEOUT, SIGN_CALL_MIN_TIMEOUT)
from .selfcustody import (POA_CHAIN_ID, SELF_CUSTODY_RECEIPT_ROUTE, poa_canonical, base58_encode, base58_decode, poa_txid, poa_to_micros, micros_to_poa,
                          check_signer_hook, read_next_nonce, read_chain_id, build_unsigned_tx, sign_tx, submit_signed_tx, submit_v2_intent,
                          V2_FILL_MAX_AGE_S, V2_FILL_CLOCK_SKEW_S, receipt_message,
                          sign_offer_receipt, post_signed_receipt, intent_request, self_custody_broadcast_gate,
                          self_custody_maker_preflight, CHAINS_MAP_UNVERIFIED, CHAINS_UPDATE_NEXT_STEP, SELF_CUSTODY_READ_TIMEOUT_S,
                          verify_offer_receipt, build_self_custody_fill, v2_fill_offer_row_reason, resolve_offer_version, reread_submit_outcome, submission_landed, SUBMISSION_CHECK_MIN_INTERVAL_S, SUBMISSION_CHECK_MAX_CHECKS, SUBMISSION_CHECK_MAX_WAIT_S, FILL_SUBMIT_TIMEOUT_S, RECEIPT_NOT_VERIFIED, RECV_SIG_REQUIRED)
from .autosign import (auto_sign_receipts, offer_terms_of, compare_offer_terms, reset_auto_sign_dedupe, maybe_start_auto_sign_after_offer, AUTO_SIGN_ONE_LINER, AUTO_SIGN_POLL_S, AUTO_SIGN_MIN_POLL_S,
                       AUTO_SIGN_MAX_BACKOFF_S, AUTO_SIGN_READ_TIMEOUT_S, AUTO_SIGN_SKIP_REASONS, AutoSignHandle)
from .autopay import (auto_pay_receipts, check_payer_hook, memo_of, reset_auto_pay_dedupe, AutoPayHandle, AUTO_PAY_POLL_S, AUTO_PAY_MIN_POLL_S,
                      AUTO_PAY_MAX_BACKOFF_S, AUTO_PAY_READ_TIMEOUT_S, AUTO_PAY_SKIP_REASONS)
from .risk import risk_limits, RiskLimits, MemoryUsageLog, RISK_DEFAULTS, KILL_SWITCH_ENV
from .intents import scope_pending_receipts, fill_beats_book, release_of, OFFER_OPEN_STATES, W18_OBSERVED_LAG_S
from .flow import INTENT_SETTLE, INTENT_SETTLE_POLL
from .autosign import AUTO_SIGN_FAST_MIN_POLL_S, AUTO_SIGN_FAST_WINDOW_S
from .evm import keccak256, keccak256_hex, eip191_recover, verify_eip191, evm_payment_landed, eth_to_wei, is_evm_chain, EVM_CHAINS
from .ledger import pnl_row, pnl_summary, pnl_ledger, pnl_from_swaps, FEE_BP_DEFAULT
from .quote import quote_plan, auto_quote, scan_book, taker_scanner, AUTO_QUOTE_POLL_S, SCANNER_POLL_S
from .market import SWAP_FEE_BP, no_fee_override, fx_rate, recent_trades, best_quote, book_cost, best_offer, best_offers, book_deltas, BOOK_DELTA_TYPES, BOOK_DELTAS_STREAM_PATH, delta_stream_event, pending_swaps, clean_pending_takes, MY_SWAPS_PENDING_PATH, MY_SWAPS_PENDING_MAX
from .scan_sync import fresh_health, fast_index, price_fields
from .feed import event_feed, parse_swap_events_sse, FEED_TYPES, FEED_POLL_S
from .daemon import swap_daemon, memory_journal, file_journal, replay_journal, default_file_journal, default_journal_path
from .takes import (swap_takes, parse_maker_record, rate_label, MakerRecords, list_swaps, NO_RESOLVED_TAKES, TAKE_PATHS, MAKER_FRESH_S, MAKER_RETRY_S)
from .taker import (build_take_stash, parse_take_stash, unsupported_stash, is_stash_terminal, TAKE_STASH_PATH, TAKE_STASH_STATES, TAKE_STASH_TERMINAL,
                    ORDERS_PATH, ORDERS_REVOKABLE_STATES, parse_orders_revoke, parse_orders_revoke_submit, unsupported_revoke, unsupported_revoke_submit)
from .takeprep import (build_buy_prepare, parse_buy_prepare, unsupported_buy_prepare, prepare_refused, BUY_PREPARE_PATH, PREPARE_TX_KINDS, PREPARE_REFUSAL_CODES)
from .swappay import (check_v2_payment_shape, decode_solana_payment, expected_v2_fee_lamports, SYSTEM_PROGRAM_ID, V2_PAYMENT_REASONS, check_v2_bundled_fee_shape, MEMO_PROGRAM_ID)
from .maker import ladder_plan, parse_ladder, split_micros, rung_prices, LADDER_CURVES, LADDER_MAX_STEPS, POA_MICROS
from .maker import parse_maker_overview, parse_maker_tools
from .webhooks import (verify_signature, parse_event, verify_swap_signature, parse_swap_event, verify_any, SignatureError)

__all__ = ["offer_status_verdict", "swap_takes", "parse_maker_record", "rate_label", "MakerRecords", "list_swaps", "NO_RESOLVED_TAKES", "TAKE_PATHS", "MAKER_FRESH_S", "MAKER_RETRY_S", "keccak256", "keccak256_hex", "eip191_recover", "verify_eip191", "evm_payment_landed", "eth_to_wei", "is_evm_chain", "EVM_CHAINS", "pnl_row", "pnl_summary", "pnl_ledger", "pnl_from_swaps", "FEE_BP_DEFAULT", "quote_plan", "auto_quote", "scan_book", "taker_scanner", "AUTO_QUOTE_POLL_S", "SCANNER_POLL_S", "SWAP_FEE_BP", "no_fee_override", "fx_rate", "recent_trades", "best_quote", "book_cost", "best_offer", "best_offers", "book_deltas", "BOOK_DELTA_TYPES", "BOOK_DELTAS_STREAM_PATH", "delta_stream_event", "pending_swaps", "clean_pending_takes", "MY_SWAPS_PENDING_PATH", "MY_SWAPS_PENDING_MAX", "fresh_health", "fast_index", "price_fields", "event_feed", "parse_sse", "parse_swap_events_sse", "FEED_TYPES", "FEED_POLL_S", "swap_daemon", "memory_journal", "file_journal", "replay_journal", "auto_pay_receipts", "check_payer_hook", "memo_of", "reset_auto_pay_dedupe", "AutoPayHandle", "AUTO_PAY_POLL_S", "AUTO_PAY_MIN_POLL_S", "AUTO_PAY_MAX_BACKOFF_S", "AUTO_PAY_READ_TIMEOUT_S", "AUTO_PAY_SKIP_REASONS", "risk_limits", "RiskLimits", "MemoryUsageLog", "RISK_DEFAULTS", "KILL_SWITCH_ENV", "scope_pending_receipts", "fill_beats_book", "release_of", "RELEASE_SOURCE", "OFFER_OPEN_STATES", "W18_OBSERVED_LAG_S", "INTENT_SETTLE", "INTENT_SETTLE_POLL", "AUTO_SIGN_FAST_MIN_POLL_S", "AUTO_SIGN_FAST_WINDOW_S", "trade_timing", "TRADE_STEPS", "TRADE_STEP_MEDIANS_S", "TRADE_RELEASE_MODES", "SWAP_RELEASE_ON_QUORUM_AT", "release_mode_of", "quorum_via_of", "LOOSE_ATTESTATION_OFF_FROM_EPOCH", "swap_flow_shape", "SWAP_FLOW_VERSIONS", "BUY_FLOW_V1_STEPS", "BUY_APPROVALS_V1", "BUY_FLOW_V2_STEPS", "BUY_APPROVALS_V2", "account", "parse_account", "receipt_age", "spoken_for_of", "dedupe_pending_receipts", "next_take_ready", "take_path", "SELF_CUSTODY_TAKE_UNSUPPORTED", "Client", "ScanClient", "SwapClient", "DEFAULT_BASE", "SWAP_BASE", "PoascanError", "BadRequest", "Forbidden", "Unauthorized", "NotFound", "build_take_stash", "parse_take_stash", "unsupported_stash", "is_stash_terminal", "TAKE_STASH_PATH", "TAKE_STASH_STATES", "TAKE_STASH_TERMINAL", "ORDERS_PATH", "ORDERS_REVOKABLE_STATES", "parse_orders_revoke", "parse_orders_revoke_submit", "unsupported_revoke", "unsupported_revoke_submit", "build_buy_prepare", "parse_buy_prepare", "unsupported_buy_prepare", "prepare_refused", "BUY_PREPARE_PATH", "PREPARE_TX_KINDS", "PREPARE_REFUSAL_CODES", "check_v2_payment_shape", "decode_solana_payment", "expected_v2_fee_lamports", "SYSTEM_PROGRAM_ID", "V2_PAYMENT_REASONS", "check_v2_bundled_fee_shape", "MEMO_PROGRAM_ID", "build_v2_prepare_take", "read_v2_prepare_take", "read_v2_bundled_fee", "plan_v2_take_payment", "v2_fee_next_step", "serialize_v2_bundled_tx", "build_v2_fill_envelope", "plan_v2_self_custody_take", "validate_v2_signed_fill", "ladder_plan", "parse_ladder", "split_micros", "rung_prices", "LADDER_CURVES", "LADDER_MAX_STEPS", "POA_MICROS", "parse_maker_overview", "parse_maker_tools",
           "RateLimited", "Unavailable", "HostNotAllowed", "ResponseTooLarge", "RetryAfterTooLong", "RedirectRefused",
           "clean_text", "is_missing", "is_warming", "warming_info", "or_none", "verify_signature", "parse_event", "verify_swap_signature", "parse_swap_event", "verify_any",
           "SignatureError", "models", "FillResult", "FillTimeout", "judge_fill", "parse_sse", "sse_stream", "STREAMS", "PAYOUT_STATES", "BookPayoutState", "payout_state_of", "SwapStage", "OfferState", "SWAP_STAGES", "OFFER_STATES", "POA_UNIT", "OFFER_TTL", "V2_MIN_GIVE_POA", "poa", "stage_of", "quote_result",
           "new_idempotency_key", "is_idempotency_key", "MemoryKeyStore", "FileKeyStore", "FileStateStore", "IdempotencyKeys", "is_unknown_write_outcome", "maker_offer_plan",
           "quote_to_take", "preflight", "quote_checked", "compose_checked", "routed_offer_ids", "routed_offer_guard", "durable_info_of", "NONCE_REFRESH_LAMPORTS", "fill_id_of", "fill_confirmed", "attestations_of", "swap_of", "scan_of", "spendable_poa", "spendable_from_row", "book_read_state", "watch_ask", "wait_for_offer", "__version__", "auto_sign_receipts", "offer_terms_of", "compare_offer_terms", "maybe_start_auto_sign_after_offer", "AUTO_SIGN_ONE_LINER", "AutoSignHandle",
           "MinepoaClient", "MINEPOA_BASE", "Conflict", "SlotLatched", "ReauthRequired", "OutcomeUnknown", "WaitTimeout", "FlowStopped", "is_latched", "parse_warming", "classify_error", "normalize_fee",
           "ALERT_TYPES", "parse_alert", "canonical_json", "alert_subscription_body", "subscribe_alerts", "alerts_replay", "alerts_pending", "alerts_get", "alerts_test", "alerts_remove", "verify_alert_signature", "alert_events", "on_event",
           "OFFER_STAGES", "END_STAGES", "FLOW_STAGES", "offer_stage_of", "payment_ref_from", "payment_landed_mark", "broadcast_of", "receipt_signed_of", "fill_txid_of", "take_conflict_of", "take_error_of", "redact_take_error", "read_minepoa_fill", "MINEPOA_READ_TIMEOUT", "is_legacy_taking_store", "migrate_take_store", "broadcast_held", "complete_call", "sign_receipt", "read_receipt_state", "orphan_payment", "order_intents", "normalize_intent", "multi_intent_view", "other_taker_intent_check", "reconcile_receipt_signed", "read_offer_state", "offer_open_of", "SCOPED_RECEIPT_ROUTE", "ORPHAN_REFUND_PATH", "consistent_stage", "epoch_warm_of", "test_mark_of", "TAKE_TIMEOUT", "TAKER_BROADCAST_TIMEOUT", "DURABLE_BUILD_TTL_S", "window", "wait_until_ready", "wait_for", "settlement", "refunds_by_offer", "refunds_from_record", "refunds_from_status", "unwrap_swap_row", "MemoryStateStore",
           "MemoryLockStore", "FileLockStore", "OnceLock", "once_lock", "redact", "redact_value", "RedactingLogger", "redacting_logger", "poll_job", "reclaim", "create_offer_safe", "release_one", "receipt_guard", "take_flow", "note_take_ref", "coalesce_take_replies", "DUPLICATE_REF", "HOSTED_V2_POLL_UNAVAILABLE", "SWAP_V2_UNVERIFIED",
           "POA_CHAIN_ID", "SELF_CUSTODY_RECEIPT_ROUTE", "poa_canonical", "base58_encode", "base58_decode", "poa_txid", "poa_to_micros", "micros_to_poa",
           "check_signer_hook", "read_next_nonce", "read_chain_id", "build_unsigned_tx", "sign_tx", "submit_signed_tx", "submit_v2_intent",
           "V2_FILL_MAX_AGE_S", "V2_FILL_CLOCK_SKEW_S", "receipt_message",
           "sign_offer_receipt", "post_signed_receipt", "intent_request", "self_custody_broadcast_gate", "resolve_offer_version",
           "SWAP_LIMITS", "SWAP_V2_FIELDS", "validate_swap_ask", "validate_swap_ttl", "validate_swap_offer", "is_swap_v2_offer",
           "SWAP_V2_MIN_WANT", "swap_v2_min_want", "check_swap_v2_min_want", "SWAP_V2_MIN_GIVE", "swap_v2_min_give", "check_swap_v2_min_give", "swap_v2_cancel_after", "check_swap_v2_cancel_grace",
           "V2_ERROR_CODES", "V2_ERROR_KINDS", "v2_error_of", "is_v2_error_code",
           "V1_RECEIPT_CUTOFF_S", "receipt_pay_gate", "SWAP_REFUSAL_REASONS", "read_swap_refusal", "read_self_custody_intent_reply",
           "v2_status_gate", "read_v2_status_gate", "parse_start_agent", "read_start_agent", "lot_min_poa_of",
           "build_v2_wallet_check", "read_v2_wallet_check", "build_v2_payment", "read_v2_payment", "build_v2_take", "read_v2_take",
           "build_v2_self_custody_take", "read_v2_self_custody_take", "build_v2_fee", "read_v2_fee", "verify_v2_fee_memo",
           "build_v2_fee_check", "read_v2_fee_check", "v2_fee_unlock", "v2_swap_row_fields", "build_swaps_quote",
           "swap_tx_placeholder", "read_swap_tx", "resolve_swap_tx", "v2_hung_take_recovery",
           "V2_INTENT", "V2_RESERVE_CODES", "is_v2_paused", "v2_min_want", "v2_min_give", "validate_v2_offer", "v2_cancel_guard", "validate_v2_fill", "build_v2_intent_reserve", "build_hosted_v2_intent_reserve", "v2_intent_status_path", "hosted_v2_intent_status_path", "read_v2_intent", "read_v2_intent_list", "classify_v2_fill_error", "V2_LATE_PAYMENT_WINDOW_S", "v2_reservation_ttl", "v2_cutoff_guard", "v2_reservation_life", "v2_pre_sign_guard", "v2_ref_spent_guard", "HOSTED_V2", "HOSTED_V2_ROUTES", "HOSTED_V2_CODES", "hosted_v2_decision", "classify_hosted_v2_reply", "build_hosted_v2_swap_take", "read_hosted_v2_swap_take", "v2_outcome",
           "V2_MAX_TX_AGE_S", "V2_MAX_TX_AGE_PARAM", "V2_PAUSED_PARAM", "v2_max_tx_age_s", "v2_reserve_pause_guard", "v2_pause_held_decision",
           "SwapValidationError", "SwapV2UnsupportedError", "is_swap_v2_unsupported", "SdkUpgradeRequired", "sdk_user_agent"]
