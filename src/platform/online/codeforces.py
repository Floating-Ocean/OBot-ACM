import random
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import pixie
from thefuzz import process

from src.core.lib.cf_rating_calc import PredictResult, Contestant, predict
from src.core.util.tools import fetch_url_json, format_timestamp, get_week_start_timestamp, \
    get_today_start_timestamp, format_timestamp_diff, format_seconds, format_int_delta, \
    decode_range, check_intersect, get_today_timestamp_range
from src.data.data_cf_magic import get_magic_rank
from src.platform.model import CompetitivePlatform, Contest, UserLastContest
from src.render.pixie.render_user_card import UserCardInfo, UserCardRenderer, UserCardSection


@dataclass
class ProbInfo:
    tag: str
    limit: str | None
    newer: bool


class Codeforces(CompetitivePlatform):
    platform_name = "Codeforces"
    logo_url = "https://codeforces.org/s/24321/images/codeforces-sponsored-by-ton.png"
    rated_rks = {
        (-float('inf'), 1200): 'N',  # Newbie
        (1200, 1400): 'P',  # Pupil
        (1400, 1600): 'S',  # Specialist
        (1600, 1900): 'E',  # Expert
        (1900, 2100): 'CM',  # Candidate Master
        (2100, 2300): 'M',  # Master
        (2300, 2400): 'IM',  # International Master
        (2400, 2600): 'GM',  # Grandmaster
        (2600, 3000): 'IGM',  # International Grandmaster
        (3000, 4000): 'LGM',  # Legendary Grandmaster
        (4000, float('inf')): 'T'  # The Ones Who Reach 4000
    }
    rks_color = {
        'N': '#808080',
        'P': '#008000',
        'S': '#03a89e',
        'E': '#0000ff',
        'CM': '#aa00aa',
        'M': '#ff8c00',
        'IM': '#bbbb00',
        'GM': '#ff0000',
        'IGM': '#ff0000',
        'LGM': '#ff0000',
        'T': '#ff0000'
    }
    rank_abbr = {
        "newbie": "N",
        "pupil": "P",
        "specialist": "S",
        "expert": "E",
        "candidate master": "CM",
        "master": "M",
        "international master": "IM",
        "grandmaster": "GM",
        "international grandmaster": "IGM",
        "legendary grandmaster": "LGM",
        "the ones who reach 4000": "T"
    }

    @classmethod
    def _decode_api_url(cls, api: str, **kwargs) -> str:
        url = f"https://codeforces.com/api/{api}"
        if kwargs:
            payload = urlencode({k.strip("_"): v for k, v in kwargs.items()}, doseq=True)
            url = f"{url}?{payload}"
        return url

    @classmethod
    def _api(cls, api: str, **kwargs) -> dict:
        """传递参数构造 payload，添加首尾下划线可避免与关键词冲突"""
        url = cls._decode_api_url(api, **kwargs)
        json_data = fetch_url_json(url)
        return json_data['result']

    @classmethod
    def _api_with_check(cls, api: str, **kwargs) -> dict | None:
        """
        调用 api，并检查请求是否 OK
        传递参数构造 payload，添加首尾下划线可避免与关键词冲突
        """
        url = cls._decode_api_url(api, **kwargs)
        json_data = fetch_url_json(url, accept_codes=[200, 400])  # Failed 的时候 code 为 400
        if json_data['status'] == "OK":
            return json_data['result']
        return None

    @classmethod
    def _format_verdict(cls, verdict: str, passed_count: int) -> str:
        verdict = verdict.replace("_", " ").capitalize()
        if verdict == "Ok":
            return "Accepted"
        if verdict in ("Skipped", "Compilation error"):
            return verdict
        if verdict == "Challenged":
            return "Hacked"
        if verdict == "Testing":
            return f"Running on test {passed_count + 1}"
        return f"{verdict} on test {passed_count + 1}"

    @classmethod
    def _format_contest_name(cls, name: str) -> str:
        """aaa.bbb -> aaaBbb"""
        return re.sub(r'(\w+)\.(\w+)', lambda m: m.group(1) + m.group(2).capitalize(), name)

    @classmethod
    def _format_rank_alias(cls, rating: int) -> str:
        return next((rk for (l, r), rk in cls.rated_rks.items() if l <= rating < r), 'N')

    @classmethod
    def _format_rank_alias_by_name(cls, rank_name: str) -> str:
        return cls.rank_abbr.get(rank_name.lower(), 'N')

    @classmethod
    def normalize_rank_name(cls, rank: str) -> str | None:
        """将段位全名或缩写规范化为展示用段位名"""
        rank = ' '.join(rank.lower().split())
        if rank in cls.rank_abbr:
            return rank.title()
        for name, abbr in cls.rank_abbr.items():
            if rank == abbr.lower():
                return name.title()
        return None

    @classmethod
    def _format_rank_delta(cls, old_rating: int, delta: int) -> str:
        old_rk = cls._format_rank_alias(old_rating)
        new_rk = cls._format_rank_alias(old_rating + delta)
        if old_rk == new_rk:
            return "段位无变化"
        return f"段位变化 {old_rk}->{new_rk}"

    @classmethod
    def _format_standing(cls, standing: dict, contest_id: str) -> str:
        participant_types = {
            "CONTESTANT": "参赛",
            "PRACTICE": "练习",
            "VIRTUAL": "虚拟参赛",
            "MANAGER": "管理比赛",
            "OUT_OF_COMPETITION": "打星参赛"
        }
        member_info = "以个人为单位"
        if 'teamId' in standing['party']:
            member_info = f"作为团队 {standing['party']['teamName']} 的一员"
        member_info += participant_types[standing['party']['participantType']]
        if standing['party']['ghost']:
            member_info += " (Ghost)"

        accepted_prob_count = len([prob for prob in standing['problemResults']
                                   if 'bestSubmissionTimeSeconds' in prob])
        rejected_attempt_count = sum(prob['rejectedAttemptCount']
                                     for prob in standing['problemResults'])
        submission_info = f"通过 {accepted_prob_count} 题" if accepted_prob_count > 0 else "暂无题目通过"
        submission_info += (f"，包含 {rejected_attempt_count} 次失败尝试"
                            if rejected_attempt_count > 0 else "，无失败尝试")

        real_rank = standing['rank']
        contestant_predictions = ""
        if standing['party']['participantType'] == 'CONTESTANT':
            all_predictions = cls._fetch_contest_predict(contest_id)
            if (not isinstance(all_predictions, int) and
                    (standing['party']['members'][0]['handle'] in all_predictions)):
                prediction = all_predictions[standing['party']['members'][0]['handle']]
                real_rank = prediction.rank
                contestant_predictions = (
                    f'\n表现分 {prediction.performance}，'
                    f'预测变化 {format_int_delta(prediction.delta)}，'
                    f'{cls._format_rank_delta(prediction.rating, prediction.delta)}'
                )

        striped_points = f"{standing['points']}".rstrip('0').rstrip('.')
        contestant_info = f"位次 {real_rank}，总分 {striped_points}，总罚时 {standing['penalty']}"
        hack_info = "Hack "
        hack_prop = []
        if standing['successfulHackCount'] > 0:
            hack_prop.append(format_int_delta(standing['successfulHackCount']))
        if standing['unsuccessfulHackCount'] > 0:
            hack_prop.append(format_int_delta(standing['unsuccessfulHackCount']))
        if len(hack_prop) > 0:
            hack_info += ':'.join(hack_prop)
            contestant_info += f"，{hack_info}"
        contestant_info += contestant_predictions

        if standing['party']['participantType'] == 'PRACTICE':
            contestant_info = None

        return '\n'.join([section for section in [member_info, submission_info, contestant_info]
                          if section is not None])

    @classmethod
    def _format_phase(cls, phase: str) -> str:
        formatter = {
            'BEFORE': '即将开始',
            'CODING': '正在比赛中',
            'PENDING_SYSTEM_TEST': '正在等待重测',
            'SYSTEM_TEST': '正在重测中',
            'FINISHED': '已结束'
        }
        if phase in formatter:
            return formatter[phase]
        raise ValueError(f'Invalid phase: {phase}')

    @classmethod
    def _format_contest(cls, contest: dict) -> str:
        phase = format_timestamp_diff(contest['relativeTimeSeconds'])
        if contest['phase'] in ['CODING', 'PENDING_SYSTEM_TEST', 'SYSTEM_TEST']:
            phase = cls._format_phase(contest['phase'])
        return (f"[{contest['id']}] {cls._format_contest_name(contest['name'])}\n"
                f"{phase}, "
                f"{format_timestamp(contest['startTimeSeconds'])}\n"
                f"持续 {format_seconds(contest['durationSeconds'])}, {contest['type']} 赛制")

    @classmethod
    def _adjust_old_ratings(cls, contest_id: int, rating_changes: list) -> dict:
        """
        Adapted from carrot at
        https://github.com/meooow25/carrot/blob/master/carrot/src/background/cache/contests-complete.js

        Note: This a band-aid for CF's fake ratings (see GitHub #18).
        If CF tells us that a user had rating 0, we consider that the user is in fact unrated.
        This unfortunately means that a user who truly has rating 0 will be considered to have
        DEFAULT_RATING, but such cases are unlikely compared to the regular presence of unrated
        users.
        """
        if contest_id < 1360:  # FAKE_RATINGS_SINCE_CONTEST
            return {change['handle']: {'oldRating': change['oldRating'],
                                       'realChange': (change['oldRating'], change['newRating'])}
                    for change in rating_changes}

        def _adjust(old: int) -> int:
            return 1400 if old == 0 else old  # NEW_DEFAULT_RATING

        return {change['handle']: {'oldRating': _adjust(change['oldRating']),
                                   'realChange': (change['oldRating'], change['newRating'])}
                for change in rating_changes}

    @classmethod
    def _is_old_contest(cls, contest: dict) -> bool:
        """
        Adapted from carrot at
        https://github.com/meooow25/carrot/blob/master/carrot/src/background/cache/contests-complete.js
        """
        days_since_contest_end = (
                (time.time() - contest['startTimeSeconds'] - contest['durationSeconds'])
                / (60 * 60 * 24)
        )
        return days_since_contest_end > 3  # RATING_PENDING_MAX_DAYS

    @classmethod
    def _get_predicted_prefs(cls, standings: dict) -> dict[str, PredictResult] | None:
        """
        Adapted from carrot at
        https://github.com/meooow25/carrot/blob/master/carrot/src/background/cache/contests-complete.js
        """
        ratings = cls._api('user.ratedList', activeOnly=False,
                           contestId=standings['contest']['id'])
        ratings = {user['handle']: user['rating'] for user in ratings}

        is_edu_round = 'educational' in standings['contest']['name'].lower()
        rows = standings['rows']
        if is_edu_round:
            # For educational rounds,
            # standings include contestants for whom the contest is not rated.
            rows = [row for row in standings['rows'] if
                    row['party']['members'][0]['handle'] in ratings and
                    row['party']['members'][0]['handle'] < 2100]  # EDU_ROUND_RATED_THRESHOLD

        contestants = [Contestant(
            handle=row['party']['members'][0]['handle'],
            points=row['points'],
            penalty=row['penalty'],
            rating=(1400 if row['party']['members'][0]['handle'] not in ratings
                    else ratings[row['party']['members'][0]['handle']])
        ) for row in rows]

        return predict(contestants, True)

    @classmethod
    def _get_final_prefs(cls, standings: dict,
                         old_ratings: dict) -> dict[str, PredictResult] | None:
        """
        Adapted from carrot at
        https://github.com/meooow25/carrot/blob/master/carrot/src/background/cache/contests-complete.js
        """
        rows = [row for row in standings['rows'] if
                row['party']['members'][0]['handle'] in old_ratings]

        contestants = [Contestant(
            handle=row['party']['members'][0]['handle'],
            points=row['points'],
            penalty=row['penalty'],
            rating=old_ratings[row['party']['members'][0]['handle']]['oldRating'],
            real_change=old_ratings[row['party']['members'][0]['handle']]['realChange']
        ) for row in rows]

        return predict(contestants, True)

    @classmethod
    def _fetch_contest_list_all(cls) -> list[dict]:
        contest_list = cls._api('contest.list')
        contest_list = list(contest_list)
        if len(contest_list) == 0:
            return []

        return contest_list

    @classmethod
    def _fetch_contest_predict(cls, contest_id: str) -> dict[str, PredictResult] | int:
        """
        Adapted from carrot at
        https://github.com/meooow25/carrot/blob/master/carrot/src/background/cache/contests-complete.js
        and
        https://github.com/meooow25/carrot/blob/master/carrot/src/background/background.js
        """
        standings = cls._api('contest.standings', contestId=contest_id)
        rated, old_ratings = None, None

        if standings['contest']['phase'] == 'FINISHED':
            rating_changes = cls._api_with_check('contest.ratingChanges', contestId=contest_id)
            if rating_changes is None:
                rated = False
            else:
                rating_changes = list(rating_changes)
                if len(rating_changes) > 0:
                    rated = True
                    old_ratings = cls._adjust_old_ratings(int(contest_id), rating_changes)

        if rated is None and cls._is_old_contest(standings['contest']):
            rated = False

        contest_finished = rated is not None

        if contest_finished:
            if not rated:
                return 1

            # We can ensure that old_ratings is not None
            result = cls._get_final_prefs(standings, old_ratings)
            return result

        if (standings['contest']['name'].lower()
                in ['unrated', 'fools', 'q#', 'kotlin', 'marathon', 'teams']):  # UNRATED_HINTS
            return 1

        if any('teamId' in standing for standing in standings['rows']):
            return 1

        result = cls._get_predicted_prefs(standings)
        return result

    @classmethod
    def _format_social_info(cls, info: dict, i18n: tuple[str, str] = ("来自", "地球")) -> list[str]:
        social_info, identity, name = [], [], []
        if 'firstName' in info:
            name.append(info['firstName'])
        if 'lastName' in info:
            name.append(info['lastName'])
        if len(name) > 0:
            identity.append(' '.join(name))
        if 'city' in info:
            identity.append(info['city'])
        if 'country' in info:
            identity.append(info['country'])
        if len(identity) > 0:
            social_info.append(', '.join(identity))
        if 'organization' in info:
            if len(info['organization']) == 0:  # meme
                info['organization'] = i18n[1]
            social_info.append(f"{i18n[0]} {info['organization']}")
        return social_info

    @classmethod
    def _get_contest_list(cls) -> tuple[list[Contest], list[Contest], list[Contest]]:
        contest_list = cls._fetch_contest_list_all()

        def _pack_contest(contest: dict) -> Contest:
            return Contest(
                platform=cls.platform_name,
                abbr=f"CF{contest['id']}",
                name=contest['name'],
                phase=cls._format_phase(contest['phase']),
                start_time=contest['startTimeSeconds'],
                duration=contest['durationSeconds'],
                supplement=f"{contest['type']} 赛制"
            )

        running_contests = [
            _pack_contest(contest) for contest in contest_list
            if contest['phase'] not in ['BEFORE', 'FINISHED']
               and contest['startTimeSeconds'] + contest['durationSeconds']
               >= get_today_start_timestamp() - 7 * 24 * 60 * 60  # 不考虑结束后一周还不重测的比赛
        ]
        upcoming_contests = [
            _pack_contest(contest) for contest in contest_list if contest['phase'] == 'BEFORE'
        ]
        finished_contests = [
            _pack_contest(contest) for contest in contest_list
            if contest['phase'] == 'FINISHED' and check_intersect(
                range1=get_today_timestamp_range(),
                range2=(contest['startTimeSeconds'],
                        contest['startTimeSeconds'] + contest['durationSeconds'])
            )
        ]  # 所有和今天有交集的已结束比赛

        if len(finished_contests) == 0:
            last_finished = next((c for c in contest_list if c['phase'] == 'FINISHED'), None)
            if last_finished:
                finished_contests = [_pack_contest(last_finished)]

        return running_contests, upcoming_contests, finished_contests

    @classmethod
    def get_prob_tags_all(cls) -> list[str]:
        problems = cls._api('problemset.problems')
        tags = []
        for problem in problems['problems']:
            for tag in problem['tags']:
                tags.append(tag.replace(" ", "-"))
        tags = sorted(set(tags))
        return tags

    @classmethod
    def get_prob_filtered(cls, prob_info: ProbInfo,
                          excludes: set[str] | None = None) -> dict | None:
        """
        根据tag、是否非远古题、难度范围和排除题目进行随机选题
        excludes 列表项格式为 contestId + index
        """
        if prob_info.tag == "all":
            problems = cls._api('problemset.problems')
        else:
            problems = cls._api('problemset.problems', tags=prob_info.tag.replace("-", " "))

        filtered_data = problems['problems']
        if prob_info.limit is not None:
            min_point, max_point = decode_range(prob_info.limit, length=(3, 4))
            filtered_data = [prob for prob in problems['problems']
                             if 'rating' in prob and min_point <= prob['rating'] <= max_point]
        if prob_info.newer:
            filtered_data = [prob for prob in filtered_data if prob['contestId'] >= 1000]

        if excludes is not None:
            filtered_data = [prob for prob in filtered_data
                             if f'{prob["contestId"]}{prob["index"]}' not in excludes]

        return random.choice(filtered_data) if len(filtered_data) > 0 else None

    @classmethod
    def get_prob_status(cls, handle: str, establish_time: int,
                        contest_id: int, index: str) -> tuple[bool, int] | None:
        """
        获取过题状态以及罚时 (类ICPC，错误提交*1 = 罚时20min, AC之后的提交不计)
        """
        submissions = cls._api_with_check('contest.status', contestId=contest_id, handle=handle)
        if not submissions:
            return None

        accepted = False
        penalty = 0

        skip_verdicts = [
            "COMPILATION_ERROR", "SKIPPED", "TESTING", "SUBMITTED"
        ]
        submissions = list(submissions)
        submissions.reverse()

        for submission in submissions:
            if submission['problem']['index'] != index:
                continue
            if 'verdict' not in submission or submission['verdict'] in skip_verdicts:
                continue
            if submission['creationTimeSeconds'] < establish_time:
                continue
            if submission['verdict'] == 'OK':
                penalty += (submission['creationTimeSeconds'] - establish_time) // 60
                accepted = True
                break
            if submission['passedTestCount'] == 0:  # 排除样例1错误带来的罚时
                continue
            penalty += 20

        return accepted, penalty

    @classmethod
    def get_user_rank(cls, handle: str) -> str | None:
        info = cls._api_with_check('user.info', handles=handle)
        if not info or len(info) == 0:
            return None
        info = info[-1]
        magic_rank = get_magic_rank(info['handle'])
        if magic_rank:
            rank_alias = cls._format_rank_alias_by_name(magic_rank)
        else:
            rank_alias = cls._format_rank_alias(info['rating'])
        return f"{info['rating']} {rank_alias}"

    @classmethod
    def get_user_rating(cls, handle: str) -> int | None:
        info = cls._api_with_check('user.info', handles=handle)
        if not info or len(info) == 0:
            return None
        return info[-1]['rating']

    @classmethod
    def check_user_exists(cls, handle: str) -> bool:
        """仅判断用户是否存在，避免拉取完整信息"""
        info = cls._api_with_check('user.info', handles=handle)
        return bool(info) and len(info) > 0

    @classmethod
    def _format_submit_line(cls, submit: dict) -> str:
        """格式化单条提交记录，用于信息名片"""
        verdict = (cls._format_verdict(submit['verdict'], submit['passedTestCount'])
                   if 'verdict' in submit else "In queue")
        points = (f" *{int(submit['problem']['rating'])}"
                  if 'rating' in submit['problem'] else "")
        time_consumed = (f" · {submit['timeConsumedMillis']}ms"
                         if 'timeConsumedMillis' in submit else "")
        time_formatted = format_timestamp(submit['creationTimeSeconds'],
                                          chinese_weekday_format=False)
        return (f"P{submit['problem']['contestId']}{submit['problem']['index']}{points} · "
                f"{verdict}{time_consumed} · {time_formatted}")

    @classmethod
    def get_user_card(cls, handle: str) -> pixie.Image | None:
        info = cls._api_with_check('user.info', handles=handle)
        if not info or len(info) == 0:
            return None
        info = info[-1]
        user_handle = info['handle']

        rating, rank = 0, "Unrated"
        if 'rating' in info:
            rating = info['rating']
            rank = info['rank'].title()

        magic_rank = get_magic_rank(user_handle)
        if magic_rank:
            rank = magic_rank
            rank_alias = cls._format_rank_alias_by_name(magic_rank)
        else:
            rank_alias = cls._format_rank_alias(rating)

        timeline = []
        if 'registrationTimeSeconds' in info:
            register_time = time.strftime('%Y/%m/%d',
                                          time.localtime(info['registrationTimeSeconds']))
            timeline.append(f"注册于 {register_time}")
        if 'lastOnlineTimeSeconds' in info:
            online_diff = int(time.time()) - info['lastOnlineTimeSeconds']
            timeline.append(f"{format_timestamp_diff(online_diff)}在线")

        rating_note = ""
        if 'maxRating' in info:
            max_rating = info['maxRating']
            max_rank_alias = cls._format_rank_alias(max_rating)
            rating_note = f"最高 Rating {max_rating} {max_rank_alias}"

        last_contest = cls.get_user_last_contest(user_handle)
        status = cls.get_user_submits(user_handle)
        total_sums, weekly_sums, daily_sums = cls._count_user_solved(status)

        metrics = [
            ("通过题数", f"{total_sums}"),
            ("Rated 比赛数", f"{last_contest.rated_count if last_contest else 0}"),
            ("今日过题", f"{daily_sums}"),
            ("本周过题", f"{weekly_sums}"),
            ("贡献", f"{info['contribution']}"),
            ("粉丝", f"{info['friendOfCount']}")
        ]

        sections = []
        if last_contest:
            contest_lines = [last_contest.name]
            if len(last_contest.details) > 0:
                contest_lines.append(' · '.join(last_contest.details))
            sections.append(UserCardSection("最近比赛", contest_lines))
        last_submits = [cls._format_submit_line(submit) for submit in status[:3]]
        if len(last_submits) > 0:
            sections.append(UserCardSection("最近提交", last_submits))

        card_info = UserCardInfo(
            platform_name=cls.platform_name,
            handle=user_handle,
            accent_color=cls.rks_color[rank_alias],
            rating=f"{rating}",
            rank=rank,
            rating_note=rating_note,
            avatar_url=cls._decode_avatar_url(info.get('titlePhoto')),
            social=cls._format_social_info(info, ('From', 'Earth')),
            timeline=timeline,
            metrics=metrics,
            sections=sections
        )
        return UserCardRenderer(card_info).render()

    @classmethod
    def _decode_avatar_url(cls, url: str | None) -> str | None:
        """https://userpic.codeforces.org 已不可用，需要换成 codeforces.com 的镜像"""
        if not url:
            return None
        return url.replace("https://userpic.codeforces.org",
                           "https://codeforces.com/userpic.codeforces.org")

    @classmethod
    def get_user_last_contest(cls, handle: str) -> UserLastContest | None:
        rating = cls._api('user.rating', handle=handle)
        rated_contests = list(rating)
        contest_count = len(rated_contests)
        if contest_count == 0:
            return UserLastContest("还未参加过 Rated 比赛")

        last = rated_contests[-1]
        return UserLastContest(
            name=cls._format_contest_name(last['contestName']),
            details=[f"位次 {last['rank']}",
                     f"比赛编号 {last['contestId']}",
                     f"Rating {format_int_delta(last['newRating'] - last['oldRating'])}"],
            rated_count=contest_count
        )

    @classmethod
    def get_user_last_submit(cls, handle: str, count: int = 5) -> str:
        status = cls._api('user.status', handle=handle, _from_=1, count=count)
        status = list(status)
        if len(status) == 0:
            return "还未提交过题目"

        info = f"最近{count}发提交:"
        for submit in status:
            info += f"\n[{submit['id']}] {cls._format_submit_line(submit)}"

        return info

    @classmethod
    def _count_user_solved(cls, status: list[dict]) -> tuple[int, int, int]:
        """统计已去重的通过题数（总 / 本周 / 今日）"""
        if len(status) == 0:
            return 0, 0, 0

        total_set, weekly_set, daily_set = set(), set(), set()
        week_start_time, today_start_time = get_week_start_timestamp(), get_today_start_timestamp()
        for submit in status:
            if submit.get('verdict') != "OK":
                continue
            current_prob = f"{submit['problem'].get('contestId')}-{submit['problem'].get('index')}"
            total_set.add(current_prob)
            if submit['creationTimeSeconds'] >= week_start_time:
                weekly_set.add(current_prob)
            if submit['creationTimeSeconds'] >= today_start_time:
                daily_set.add(current_prob)

        return len(total_set), len(weekly_set), len(daily_set)

    @classmethod
    def get_user_submits(cls, handle: str) -> list[dict]:
        return list(cls._api('user.status', handle=handle))

    @classmethod
    def get_user_submit_prob_id(cls, handle: str) -> set[str]:
        """获取用户提交过的所有题目，列表项格式为 contestId + index"""
        status = cls._api('user.status', handle=handle)
        prob_id = [(f'{submission["problem"]["contestId"]}'
                    f'{submission["problem"]["index"]}') for submission in status
                   if 'contestId' in submission['problem']]  # 特判 problemsets/acmsguru
        return set(prob_id)

    @classmethod
    def get_user_contest_standings(cls, handle: str,
                                   contest_id: str) -> tuple[str, list[str]] | None:
        standings = cls._api_with_check('contest.standings',
                                        handles=handle, contestId=contest_id, showUnofficial=True)
        if not standings:
            return None

        contest_info = cls._format_contest(standings['contest'])
        standings_info = [cls._format_standing(standing, contest_id)
                          for standing in standings['rows']]

        return contest_info, standings_info

    @classmethod
    def validate_binding(cls, handle: str, establish_time: int) -> bool:
        """
        验证发起绑定后10分钟内在P1A有一发CE提交
        """
        submissions = cls._api('contest.status', contestId=1, handle=handle, count=1)
        if len(submissions) == 0:
            return False

        last_submission = submissions[-1]
        if last_submission['problem']['index'] != 'A':
            return False

        if ('verdict' not in last_submission or
                last_submission['verdict'] != 'COMPILATION_ERROR'):
            return False

        create_time = last_submission['creationTimeSeconds']
        if not establish_time <= create_time <= establish_time + 10 * 60:
            return False

        return True

    @classmethod
    def validate_prob_filtered(cls, prob_info: ProbInfo, on_tag_chosen=None) -> bool:
        """
        校验筛选条件，标签替换为匹配到的
        """
        if prob_info.tag != "all":
            all_tags = cls.get_prob_tags_all()
            if all_tags is None:
                return False
            if prob_info.tag not in all_tags:  # 模糊匹配
                closet_tag = process.extract(prob_info.tag, all_tags, limit=1)[0]
                if closet_tag[1] < 60:
                    return False
                prob_info.tag = closet_tag[0]
                if on_tag_chosen is not None:
                    on_tag_chosen(f"标签最佳匹配: {prob_info.tag}")

        if prob_info.limit is not None:
            min_point, _ = decode_range(prob_info.limit, length=(3, 4))
            if min_point in [-2, -3]:
                return False

        return True
