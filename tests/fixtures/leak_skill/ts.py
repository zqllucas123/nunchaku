def calculate(signal_cfg):
    logit_sum = signal_cfg["tier2"]
    tier2_score = logit_sum * 0.5
    pt_conservative = max(tier2_score, 0)
    return pt_conservative


def _calculate_swe4_result_logit(signal_cfg):
    return signal_cfg["tau_alpha"]
