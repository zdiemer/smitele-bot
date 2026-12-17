import asyncio
import io
import itertools
import os
from datetime import datetime, timedelta
from json.decoder import JSONDecodeError
from typing import Any, Awaitable, Callable, Dict, List, Set, Tuple

import numpy as np
import pandas as pd
import ujson as json
from aiohttp import ClientConnectionError, ContentTypeError

from unidecode import unidecode

import build_features
import credentials
import match_storage
import paths
from game import Game
from god import God
from god_types import GodId
from item import Item
from HirezAPI import Smite, QueueId, TRANSIENT_ERRORS


# Load every player row even when an aggregate is available. Only useful for
# the team-composition filters, which need per-match detail the aggregate does
# not keep — and only affordable on a small corpus.
FORCE_CORPUS_IN_MEMORY: bool = os.environ.get(
    "SMITELE_FORCE_CORPUS_IN_MEMORY", ""
) not in ("", "0", "false", "False")


class SmiteProvider(Smite):
    CONFIG_FILE: str = paths.CONFIG_FILE
    GODS_FILE: str = paths.data_file("gods.json")
    ITEMS_FILE: str = paths.data_file("items.json")
    SMITE_PATCH_VERSION_FILE: str = paths.data_file("version")

    # Which game this provider answers for. The cogs hold one per game and
    # resolve per interaction; see providers.Providers.
    game: Game = Game.SMITE

    gods: Dict[GodId, God]
    items: Dict[int, Item]
    player_matches: pd.DataFrame = None

    # The precomputed per-build win counts /build reads. None until the
    # aggregate job has run at least once, which is a normal early state.
    build_stats = None

    # Cached config values
    __config: dict = None

    __fetched_match_detail_file_names: Set[str]

    __COLUMNS_TO_EXCLUDE: List[str] = [
        "Account_Level",
        "Ban1",
        "Ban1Id",
        "Ban2",
        "Ban2Id",
        "Ban3",
        "Ban3Id",
        "Ban4",
        "Ban4Id",
        "Ban5",
        "Ban5Id",
        "Ban6",
        "Ban6Id",
        "Ban7",
        "Ban7Id",
        "Ban8",
        "Ban8Id",
        "Ban9",
        "Ban9Id",
        "Ban10",
        "Ban10Id",
        "Ban11",
        "Ban11Id",
        "Ban12",
        "Ban12Id",
        "First_Ban_Side",
        "Item_Active_1",
        "Item_Active_2",
        "Item_Active_3",
        "Item_Active_4",
        "Item_Purch_1",
        "Item_Purch_2",
        "Item_Purch_3",
        "Item_Purch_4",
        "Item_Purch_5",
        "Item_Purch_6",
        "MergedPlayers",
        "hasReplay",
        "hz_gamer_tag",
        "hz_player_name",
        "playerId",
        "playerName",
        "playerPortalId",
        "playerPortalUserId",
        "ret_msg",
        "Skin",
        "SkinId",
        "Reference_Name",
        "ActivePlayerId",
        "ActiveId3",
        "ActiveId4",
        "name",
        "TaskForce",
        "Team1Score",
        "Team2Score",
        "TeamId",
        "Team_Name",
        "Winning_TaskForce",
        "Conquest_Losses",
        "Conquest_Points",
        "Conquest_Wins",
        "Duel_Losses",
        "Duel_Points",
        "Duel_Wins",
        "Joust_Losses",
        "Joust_Points",
        "Joust_Wins",
        "Kills_Siege_Juggernaut",
        "Kills_Wild_Juggernaut",
        "Map_Game",
        "Mastery_Level",
        # Below columns may be useful later
        "Entry_Datetime",
        "Damage_Bot",
        "Damage_Done_In_Hand",
        "Damage_Done_Magical",
        "Damage_Done_Physical",
        "Damage_Mitigated",
        "Damage_Taken",
        "Damage_Taken_Magical",
        "Damage_Taken_Physical",
        "Distance_Traveled",
        "Final_Match_Level",
        "Gold_Earned",
        "Gold_Per_Minute",
        "Healing",
        "Healing_Bot",
        "Healing_Player_Self",
        "Killing_Spree",
        "Kills_Bot",
        "Kills_Double",
        "Kills_Fire_Giant",
        "Kills_First_Blood",
        "Kills_Gold_Fury",
        "Kills_Penta",
        "Kills_Phoenix",
        "Kills_Quadra",
        "Kills_Single",
        "Kills_Triple",
        "Match_Duration",
        "Minutes",
        "Multi_kill_Max",
        "Objective_Assists",
        "PartyId",
        "Region",
        "Structure_Damage",
        "Time_Dead_Seconds",
        "Time_In_Match_Seconds",
        "Towers_Destroyed",
        "Wards_Placed",
        "Camps_Cleared",
        "Surrendered",
    ]

    def __init__(self, silent: bool = False):
        if self.__config is None:
            self.__config = credentials.load("hirezDevId", "hirezAuthKey")

        self.__fetched_match_detail_file_names = set()

        super().__init__(
            self.__config["hirezAuthKey"], self.__config["hirezDevId"], silent=silent
        )

    def __match_details_file_to_dataframe(
        self, file_name: str, df: pd.DataFrame = None
    ) -> pd.DataFrame:
        if file_name in self.__fetched_match_detail_file_names:
            return df

        start = datetime.utcnow()

        # Parquet, legacy flat-list JSON and legacy match-ID-keyed JSON all
        # arrive here as the same frame; match_storage owns knowing which is
        # which, and drops the excluded columns as early as the format allows.
        match_details = match_storage.read_frame(
            file_name, exclude=self.__COLUMNS_TO_EXCLUDE
        )

        if not self._silent:
            print(
                f"Read {match_details.shape[0]:,} details from {file_name} "
                f"in {(datetime.utcnow() - start).total_seconds():.2f}s"
            )

        if df is None:
            df = match_details
        else:
            df = pd.concat([df, match_details]).drop_duplicates().reset_index(drop=True)

        self.__fetched_match_detail_file_names.add(file_name)

        return df

    def __refresh_dataframe(self):
        # The archive is read alongside the live directory. Rotating a file out
        # of the collector's working set used to hide it from the bot entirely,
        # capping builds at a 30-day window; Parquet makes the whole history
        # cheap enough to keep loaded.
        for path in match_storage.corpus_paths(
            paths.MATCH_DATA_DIR, paths.MATCH_ARCHIVE_DIR
        ):
            self.__update_player_matches(self.__match_details_file_to_dataframe(path))

    def __update_player_matches(self, new_match_details: pd.DataFrame):
        if new_match_details is None or new_match_details.shape[0] == 0:
            if not self._silent:
                print("Nothing to refresh.")
            return

        start = datetime.utcnow()

        new_match_details = new_match_details[new_match_details["GodId"] != 0]

        details_length, _ = new_match_details.shape

        # A column-wise comparison. This was a row-wise apply, which pays the
        # cost of building a Series per row to do one string equality.
        new_match_details["Win_Status"] = new_match_details["Win_Status"] == "Winner"

        new_match_details.loc[
            new_match_details["match_queue_id"] == QueueId.UNDER_30_ARENA.value,
            "match_queue_id",
        ] = QueueId.ARENA.value

        new_match_details.loc[
            new_match_details["match_queue_id"] == QueueId.UNDER_30_CONQUEST.value,
            "match_queue_id",
        ] = QueueId.CONQUEST.value

        new_match_details.loc[
            new_match_details["match_queue_id"] == QueueId.UNDER_30_JOUST.value,
            "match_queue_id",
        ] = QueueId.JOUST.value

        stop = datetime.utcnow()

        if not self._silent:
            print(f"Preprocessing DataFrame took {(stop - start).total_seconds():.2f}s")

        start = datetime.utcnow()

        if not self._silent:
            print(f"Generating Builds for {details_length:,} player rows.")

        build_features.annotate(new_match_details, self.items)

        # Drop all the columns we no longer need
        new_match_details.drop(
            columns=[
                "ActiveId1",
                "ActiveId2",
            ],
            inplace=True,
        )

        stop = datetime.utcnow()

        if not self._silent:
            print(f"Generating Builds took {(stop - start).total_seconds():.2f}s")
            # print(f"Applying team data for {new_match_details.shape[0]:,} player rows.")

        # start = datetime.utcnow()

        # new_match_details[
        #     [
        #         "AllyGodIds",
        #         "EnemyGodIds",
        #         "AllyGodTypes",
        #         "EnemyGodTypes",
        #         "AllyGodRoles",
        #         "EnemyGodRoles",
        #     ]
        # ] = new_match_details.apply(get_match_team_data, axis=1, result_type="expand")

        # stop = datetime.utcnow()

        # if not self._silent:
        #     print(f"Applying team data took {(stop - start).total_seconds():.2f}s")

        if self.player_matches is None:
            self.player_matches = new_match_details
        else:
            new_match_details = pd.concat([self.player_matches, new_match_details])
            new_match_details.drop_duplicates(inplace=True)
            new_match_details.reset_index(drop=True, inplace=True)

            self.player_matches = new_match_details

    async def create(self):
        should_refresh, current_patch = await self.__should_refresh()

        gods = await self.__load_cache(self.GODS_FILE, should_refresh, self.get_gods)

        gods_list = [God.from_json(god) for god in gods]
        self.gods = {god.id: god for god in gods_list}

        items = await self.__load_cache(self.ITEMS_FILE, should_refresh, self.get_items)

        item_list = [Item.from_json(item) for item in items]
        self.items = {item.id: item for item in item_list}

        if should_refresh:
            with open(self.SMITE_PATCH_VERSION_FILE, "w", encoding="utf-8") as file:
                file.write(str(current_patch))

    def god_by_name(self, name: str) -> God:
        """A god from however a user typed their name, or None.

        Three copies of this existed — in `Smitele.__god_by_name`, and inside
        both `GodOptions.set_option` and `BuildOptions.set_option`, where it was
        spelled `GodId[value.upper().replace(" ", "_").replace("'", "")]` with a
        comment about Chang'e. Each had to be edited in step, and none of them
        could work for a game whose gods are not `GodId` members. It lives on
        the provider now because the answer depends on which game is in play.

        Accents are folded and apostrophes dropped, so "Chang'e", "change" and
        "Chang'E" all resolve, as do "Ah Muzen Cab" and "ah muzen cab".
        """
        wanted = unidecode(str(name)).strip().lower().replace("'", "")
        if not wanted:
            return None
        for god in self.gods.values():
            if unidecode(god.name).lower().replace("'", "") == wanted:
                return god
        return None

    def god_id_from_name(self, name: str):
        """The id key for a god name, or None. See `god_by_name`."""
        god = self.god_by_name(name)
        return None if god is None else god.id

    def random_god_id(self):
        """A god id drawn from this game's roster.

        `BuildOptions` used `random.choice(list(GodId))`, which is not merely
        Smite-1-specific: it can return a god that is not in the loaded roster
        at all, since `GodId` is a checked-in enum and `gods` is what the API
        served.
        """
        import random  # noqa: PLC0415

        return random.choice(list(self.gods.keys())) if self.gods else None

    def load_build_stats(self) -> bool:
        """Load the aggregate, if one has been written.

        Reuse unchanged files: the aggregate now has millions of rows, and a
        second copy plus Parquet decoding buffers can exceed the pod limit.
        """
        import build_ranker
        from ranker_lift import RankerLift

        loaded = build_ranker.BuildStats.load(paths.MODEL_DIR, previous=self.build_stats)
        if loaded is not None:
            self.build_stats = loaded
            if not self._silent:
                print(
                    f"Loaded build aggregate: {len(loaded.builds):,} build groups",
                    flush=True,
                )
        # Written by a different job on a different schedule, so it is re-read
        # here rather than at startup — a nightly measurement that needed a
        # deploy to appear would usually be a fortnight old.
        self.ranker_lift = RankerLift.load(paths.MODEL_DIR)
        return loaded is not None

    async def load_dataframe(self):
        pd.options.mode.copy_on_write = True

        # With an aggregate present there is nothing left that needs the raw
        # rows: /build reads the aggregate, and the only other consumer is a
        # debug command reporting the frame's own size. Loading them anyway
        # would mean ~132M rows and tens of gigabytes for a corpus this size.
        if self.load_build_stats() and not FORCE_CORPUS_IN_MEMORY:
            if not self._silent:
                print(
                    "Serving builds from the aggregate; skipping corpus load.",
                    flush=True,
                )
            asyncio.get_running_loop().create_task(self.__reload_aggregate_loop())
            return
        await asyncio.to_thread(self.__refresh_dataframe)
        asyncio.get_running_loop().create_task(self.__refresh_dataframe_loop())

    async def __load_cache(
        self,
        file_name: str,
        should_refresh=False,
        refresher: Callable[[], Awaitable[Any]] = None,
    ) -> List[Any]:
        tmp: List[Any] = []
        if should_refresh:
            with open(file_name, "w", encoding="utf-8") as file:
                tmp = await self.__write_to_file_from_api(file, refresher)
        else:
            try:
                with open(file_name, "r+", encoding="utf-8") as file:
                    tmp = json.load(file)
            except (FileNotFoundError, JSONDecodeError):
                with open(file_name, "w", encoding="utf-8") as file:
                    tmp = await self.__write_to_file_from_api(file, refresher)
        return tmp

    async def __should_refresh(self) -> Tuple[bool, float]:
        try:
            current_patch = float((await self.get_patch_info())["version_string"])
        except TRANSIENT_ERRORS as error:
            # Hi-Rez's API has gone dark for days at a time (Azure gateway
            # 502s since 2026-12-14). Asking for the patch only decides whether
            # to refresh gods and items; if both are cached, serve them rather
            # than crash-loop the whole bot on startup. With no cache there is
            # nothing to serve, so the error stands.
            if not all(
                os.path.exists(f) for f in (self.GODS_FILE, self.ITEMS_FILE)
            ):
                raise
            print(
                f"Hi-Rez patch check failed ({type(error).__name__}); "
                "serving cached gods and items",
                flush=True,
            )
            return (False, None)
        try:
            with open(self.SMITE_PATCH_VERSION_FILE, "r+", encoding="utf-8") as file:
                cached_version = float(file.read())
                if current_patch > cached_version:
                    if not self._silent:
                        print(
                            f"Current local cache ({cached_version}) "
                            f"is out of date ({current_patch}), refreshing"
                        )
                    return (True, current_patch)
        except (FileNotFoundError, ValueError):
            if not self._silent:
                print("Failed to open version cache, refreshing")
            return (True, current_patch)

        return (False, None)

    async def __write_to_file_from_api(
        self, file: io.TextIOWrapper, refresher: Callable[[], Awaitable[Any]]
    ) -> Any:
        tmp = await refresher()
        json.dump(tmp, file)
        return tmp

    async def __fetch_new_match_data(self, fetch_date: datetime):
        new_match_details: pd.DataFrame = None

        for path in match_storage.corpus_paths(
            paths.MATCH_DATA_DIR, paths.MATCH_ARCHIVE_DIR
        ):
            new_match_details = self.__match_details_file_to_dataframe(
                path, new_match_details
            )

        match_ids = set()

        for queue in list(
            filter(
                lambda q: QueueId.is_normal(q) or QueueId.is_ranked(q),
                list(QueueId),
            )
        ):
            req_count = 0
            while req_count < self.MAX_RETRIES:
                try:
                    matches = await self.get_match_ids_by_queue(
                        queue,
                        fetch_date.strftime("%Y%m%d"),
                        fetch_date.hour,
                        fetch_date.minute,
                    )
                    match_ids = match_ids.union(
                        [
                            match["Match"]
                            for match in list(
                                filter(lambda m: m["Active_Flag"] == "n", matches)
                            )
                        ]
                    )
                    break
                except ClientConnectionError:
                    req_count += 1
        match_ids = list(match_ids)

        if not self._silent:
            print(f"Found {len(match_ids)} matches to fetch")

        for i in range(0, len(match_ids), 10):
            req_count = 0
            while req_count < self.MAX_RETRIES:
                try:
                    match_res = await self.get_match_details_batch(
                        match_ids[i : i + 10]
                    )

                    match_res = list(
                        filter(
                            lambda m: m is not None and m["ret_msg"] is None,
                            match_res,
                        )
                    )

                    match_details = pd.DataFrame.from_records(
                        match_res,
                        exclude=self.__COLUMNS_TO_EXCLUDE,
                    )

                    if not self._silent:
                        print(
                            f"Converted {match_details.shape[0]:,} details to DataFrame"
                        )

                    if new_match_details is None:
                        new_match_details = match_details
                    else:
                        new_match_details = (
                            pd.concat([new_match_details, match_details])
                            .drop_duplicates()
                            .reset_index(drop=True)
                        )
                    break
                except (
                    json.JSONDecodeError,
                    ClientConnectionError,
                    ContentTypeError,
                    TypeError,
                ) as e:
                    if not self._silent:
                        print(
                            f"Failed to fetch match details due to {e}{', retrying' if req_count + 1 < self.MAX_RETRIES else ''}"
                        )
                    req_count += 1

        await asyncio.to_thread(lambda: self.__update_player_matches(new_match_details))

    # How often to re-read what the nightly jobs write. They run once a day, so
    # this is about not needing a deploy to see them rather than about being
    # current to the minute.
    AGGREGATE_RELOAD_SECONDS: int = 6 * 60 * 60

    async def __reload_aggregate_loop(self):
        """Pick up a newly written aggregate, and the holdout beside it.

        Serving from the aggregate returns early from `load_dataframe`, which
        meant `load_build_stats` ran exactly once — at startup — and the comment
        on it claiming a new aggregate is "picked up without restarting the bot"
        was true of the method and false of the process. It went unnoticed
        because `upgrade.sh` runs often enough to hide it.

        It stops hiding as soon as something else writes on its own schedule:
        `buildeval` produces ranker_lift.json nightly, and a figure nothing
        reads until the next deploy is not a nightly measurement. Smite 2 has
        had this loop since it was written; this is the same thing.
        """
        while True:
            await asyncio.sleep(self.AGGREGATE_RELOAD_SECONDS)
            try:
                self.load_build_stats()
            except Exception as error:  # noqa: BLE001
                # Keeping the aggregate already in memory is strictly better
                # than dropping it: a half-written Parquet on a share is a
                # transient, and /build has something to answer with meanwhile.
                print(f"Could not reload the aggregate: {error}", flush=True)

    async def __refresh_dataframe_loop(self):
        while True:
            now = datetime.utcnow()
            wait_seconds = (10 - (now.minute % 10)) * 60

            if now.second > 0:
                wait_seconds -= now.second

            if not self._silent:
                print(f"Sleeping {wait_seconds}s for next DataFrame refresh")

            await asyncio.sleep(wait_seconds)

            request_date = datetime.utcnow()
            request_date = request_date.replace(minute=(request_date.minute // 10) * 10)
            request_date = request_date - timedelta(minutes=30)

            try:
                if not self._silent:
                    print(
                        f"Requesting matches for {request_date.strftime('%Y%m%d %H:%M')}"
                    )
                await self.__fetch_new_match_data(request_date)
            except Exception as e:
                print(f"Uncaught exception in DataFrame refreshing loop: {e}")

    # From: https://stackoverflow.com/questions/28326965/good-hash-function-for-list-of-integers-where-order-doesnt-change-value
    @staticmethod
    def triple32(x: int) -> int:
        x ^= x >> 17
        x *= 0xED5AD4BB
        x ^= x >> 11
        x *= 0xAC4C1B51
        x ^= x >> 15
        x *= 0x31848BAB
        x ^= x >> 14
        return x

    @staticmethod
    def hash_list(ints: List[int]) -> int:
        return sum(SmiteProvider.triple32(i) for i in ints)
