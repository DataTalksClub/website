"""The one tie rule every leaderboard position uses."""


def competition_ranks(scores):
    """Standard competition ranks ("1, 2, 2, 4") for scores sorted high to low.

    Equal scores share a position and the next distinct score skips the
    places the tie used, so a position always says how many people scored
    more. Before anyone has a score (every score is 0 or missing) there is
    nothing to rank, and every position is ``None``.
    """
    scores = [score or 0 for score in scores]
    if not any(score > 0 for score in scores):
        return [None] * len(scores)
    ranks = []
    previous_score = None
    rank = 0
    for index, score in enumerate(scores, 1):
        if score != previous_score:
            rank = index
            previous_score = score
        ranks.append(rank)
    return ranks


def rank_among(score, ranked_scores):
    """The position ``score`` would take among ``ranked_scores`` (high to low).

    One more than the number of scores strictly above it -- the same
    competition rule `competition_ranks` applies -- or ``None`` before anyone
    has a score.
    """
    if not any((ranked or 0) > 0 for ranked in ranked_scores):
        return None
    score = score or 0
    return 1 + sum(1 for ranked in ranked_scores if (ranked or 0) > score)
