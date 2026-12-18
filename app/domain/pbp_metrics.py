"""Optional game-log publication fields from PBPStats FullGame rows."""

PBP_COUNTS = (
    "pbp_ast_points",
    "pbp_unassisted_fgm",
    "pbp_shooting_fouls_drawn",
    "pbp_putback_pts",
    "pbp_second_chance_pts",
    "pbp_self_oreb",
    "pbp_live_tov",
    "pbp_dead_tov",
    "pbp_bad_pass_tov",
    "pbp_lost_ball_tov",
    "pbp_2pt_fouls_drawn",
    "pbp_3pt_fouls_drawn",
    "pbp_and_one_trips",
    "pbp_penalty_pts",
    "pbp_bad_pass_stl",
    "pbp_lost_ball_stl",
    "pbp_recovered_blk",
)
PBP_DISTANCES = ("pbp_avg_2pt_distance", "pbp_avg_3pt_distance")

PBP_GAME_FIELDS = ("pbp_shot_quality", *PBP_COUNTS, *PBP_DISTANCES)
PBP_RATIOS = {"PBP_SELF_FG_PCT": "PBP_UNASSISTED_FGM", "PBP_AND_ONE_PCT": "PBP_AND_ONE_TRIPS"}
PBP_MEANS = tuple(field.upper() for field in PBP_GAME_FIELDS if field.upper() not in PBP_RATIOS.values())


def pbp_rounded(key: str, value: float) -> float:
    """A play-by-play season average at the precision the game logs publish."""

    return round(value, 6 if key in PBP_RATIOS or key == "PBP_SHOT_QUALITY" else 2)
