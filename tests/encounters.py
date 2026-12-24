"""Encounter history and engine NPC presence tests. Offline, no API calls."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from game import logs
from game.encounters import (
    encounter_context,
    initialize_encounters,
    record_encounters,
)
from game.engine import EngineState, NPCRecord, PlayerCharacter
from game.memory import CampaignStore
from game.schema import (
    ArmorItem,
    ConsumableItem,
    EnemyDescriptor,
    EntityProposal,
    FactProposal,
    InventoryUpdate,
    NarratorMemoryProposals,
    NPCUpdate,
    PurchaseProposal,
    RelationProposal,
    StateChanges,
    TrinketItem,
    WeaponItem,
)
from game.session import _state_delta


class EngineNPCUpsertTests(unittest.TestCase):
    def _state(self, location: str = "Hall") -> EngineState:
        return EngineState(PlayerCharacter("Ada", "", ""), location=location, coin=50)

    def test_physical_encounter_sets_canonical_active_npc_and_current_turn(self):
        state = self._state()
        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="repairer", name="Sal Neri", aliases=["Patch"], present=True),
        ]))
        self.assertEqual(state.session_turn, 1)
        self.assertEqual(state.active_npc, "repairer")
        self.assertEqual(state.npcs["repairer"].last_seen_turn, 1)
        self.assertEqual(state.npcs["repairer"].location, "Hall")

        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="patch", name="Patch", present=True),
        ]))
        self.assertEqual(list(state.npcs), ["repairer"])
        self.assertEqual(state.active_npc, "repairer")
        self.assertEqual(state.npcs["repairer"].name, "Sal Neri")
        self.assertEqual(state.npcs["repairer"].last_seen_turn, 2)

        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="patch", present=True),
        ]))
        self.assertEqual(list(state.npcs), ["repairer"])
        self.assertEqual(state.active_npc, "repairer")
        self.assertEqual(state.npcs["repairer"].last_seen_turn, 3)

        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="sal-neri", present=True),
        ]))
        self.assertEqual(list(state.npcs), ["repairer"])
        self.assertEqual(state.active_npc, "repairer")
        self.assertEqual(state.npcs["repairer"].last_seen_turn, 4)

    def test_remote_update_does_not_mark_seen_or_move_npc(self):
        state = self._state()
        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="lead", name="Davi", present=False),
        ]))
        self.assertIsNone(state.active_npc)
        self.assertIsNone(state.npcs["lead"].location)
        self.assertEqual(state.npcs["lead"].last_seen_turn, 0)

        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="repairer", name="Sal Neri", aliases=["Patch"], present=True),
        ]))
        self.assertEqual(state.npcs["repairer"].last_seen_turn, 2)
        state.apply_state_changes(StateChanges(location="Market"))
        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="patch", name="Patch", present=False),
        ]))
        self.assertEqual(state.npcs["repairer"].location, "Hall")
        self.assertEqual(state.npcs["repairer"].last_seen_turn, 2)
        self.assertIsNone(state.active_npc)

    def test_explicit_location_is_respected_for_present_and_remote_updates(self):
        state = self._state("Hall")
        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="greta", name="Greta", location="Inn", present=True),
        ]))
        self.assertEqual(state.npcs["greta"].location, "Inn")
        self.assertEqual(state.active_npc, "greta")
        self.assertEqual(state.npcs["greta"].last_seen_turn, 1)

        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="greta", disposition_delta=1, present=True),
        ]))
        self.assertEqual(state.npcs["greta"].location, "Inn")
        self.assertEqual(state.npcs["greta"].last_seen_turn, 2)

        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="greta", location="Pump gallery", present=False),
        ]))
        self.assertEqual(state.npcs["greta"].location, "Pump gallery")
        self.assertEqual(state.npcs["greta"].last_seen_turn, 2)

    def test_non_turn_update_keeps_current_turn_number(self):
        state = self._state()
        state.session_turn = 3
        state.apply_state_changes(
            StateChanges(npcs=[NPCUpdate(id="sal", name="Sal", present=True)]),
            counts_as_turn=False,
        )
        self.assertEqual(state.session_turn, 3)
        self.assertEqual(state.npcs["sal"].last_seen_turn, 3)

    def test_present_npc_updates_location_after_lost_location_or_accompanying_move(self):
        state = self._state("Hall")
        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="sal", name="Sal", present=True),
        ]))
        state.apply_state_changes(StateChanges(
            location="Market",
            npcs=[NPCUpdate(id="sal", present=True)],
        ))
        self.assertEqual(state.npcs["sal"].location, "Market")

        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="sal", location="unknown", present=False),
        ]))
        state.apply_state_changes(StateChanges(npcs=[
            NPCUpdate(id="sal", present=True),
        ]))
        self.assertEqual(state.npcs["sal"].location, "Market")


class EncounterHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "campaign.sqlite3"
        self.store = CampaignStore(self.path)
        with self.store._connect() as db:
            initialize_encounters(db)
        self.state = EngineState(
            PlayerCharacter("Ada", "", ""), location="unknown", coin=50
        )

    def _commit(
        self,
        changes: StateChanges | None = None,
        memory: NarratorMemoryProposals | None = None,
        *,
        pass_state_changes: bool = True,
    ) -> int:
        changes = changes or StateChanges()
        before = logs._state_to_dict(self.state)
        self.state.apply_state_changes(changes)
        after = logs._state_to_dict(self.state)
        state_changes_dict = changes.model_dump(mode="json") if pass_state_changes else {}
        accepted = _state_delta(before, after)
        prepared = self.store.prepare_narrator_memory(memory or NarratorMemoryProposals())
        turn_id = self.store.commit_completed_turn(
            state_data=after,
            player_name=self.state.player.name,
            current_turn=self.state.session_turn,
            player_input="Action",
            narrative="Scene",
            state_changes=state_changes_dict,
            accepted_changes=accepted,
            narrator_memory=prepared,
        )
        return turn_id

    def _rows(self) -> list[tuple[str, int, str, str | None]]:
        with self.store._connect() as db:
            return [
                tuple(row)
                for row in db.execute(
                    """SELECT entity_id, turn_id, kind, location_id
                       FROM entity_encounters
                       ORDER BY turn_id, entity_id, kind"""
                ).fetchall()
            ]

    def test_location_arrival_revisit_and_no_idle_or_repeated_visits(self):
        t1 = self._commit(StateChanges(location="Hall"))
        self._commit(StateChanges())  # idle
        self._commit(StateChanges(location="Hall"))  # repeated exact
        self._commit(StateChanges(location="hall"))  # repeated case-only
        t5 = self._commit(StateChanges(location="Market"))
        t6 = self._commit(StateChanges(location="Hall"))

        hall = self.store.resolve_alias("Hall", kind="location")
        market = self.store.resolve_alias("Market", kind="location")
        self.assertEqual(
            self._rows(),
            [
                (hall, t1, "visited", None),
                (market, t5, "visited", None),
                (hall, t6, "visited", None),
            ],
        )
        with self.store._connect() as db:
            text = encounter_context(db, [hall, market])
        self.assertIn(f"Hall [{hall}]", text)
        self.assertIn("first turn 1, last turn 6 (2x)", text)
        self.assertIn(f"Market [{market}]", text)
        self.assertIn("visited turn 5", text)

    def test_revisit_and_adjacent_destination_reach_first_prompt(self):
        from game.session import GameSession
        self._commit(StateChanges(location="Station"))
        self._commit(StateChanges(location="Market", from_direction="east"))
        market = self.store.resolve_alias("Market", kind="location")
        self._commit(StateChanges(location="Station", from_direction="west"),
                     NarratorMemoryProposals(facts=[
                         FactProposal(subject_ref=market, text="The market gates are shut.")]))
        session = GameSession(self.state, self.store, None, "offline", logs._state_to_dict)
        self.addCleanup(session.close)
        context = session.context("I go east.")
        self.assertIn("first turn 1, last turn 3", "\n".join(context.world))
        self.assertIn("The market gates are shut.", context.retrieved)
        self.assertNotIn("The market gates are shut.", session.context("I wait.").retrieved)
        self.assertEqual(self.state.location, "Station")

    def test_present_npc_changed_alias_slug_and_no_remote_or_mentions(self):
        self._commit(StateChanges(location="Hall"))
        t2 = self._commit(StateChanges(npcs=[
            NPCUpdate(id="repairer", name="Sal Neri", aliases=["Patch"], present=True),
        ]))
        self._commit(StateChanges(npcs=[
            NPCUpdate(id="lead", name="Davi", present=False),
            NPCUpdate(id="courier", name="Milo", location="Docks", present=False),
        ]), memory=NarratorMemoryProposals(
            new_entities=[EntityProposal(temporary_id="new:v", kind="location", name="Vault")],
            facts=[FactProposal(subject_ref="new:v", text="Someone mentioned the Vault.")],
        ))
        self._commit(StateChanges(location="Market"))
        t5 = self._commit(StateChanges(npcs=[
            NPCUpdate(id="patch", name="Patch", location="Market", present=True),
        ]))
        # Remote call to Sal on turn 6 must not record an encounter.
        self._commit(StateChanges(npcs=[
            NPCUpdate(id="patch", present=False),
        ]))

        sal = self.store.resolve_alias("Sal Neri", kind="person")
        hall = self.store.resolve_alias("Hall", kind="location")
        market = self.store.resolve_alias("Market", kind="location")
        davi = self.store.resolve_alias("Davi", kind="person")
        docks = self.store.resolve_alias("Docks", kind="location")
        vault = self.store.resolve_alias("Vault", kind="location")

        rows = self._rows()
        sal_rows = [r for r in rows if r[0] == sal]
        self.assertEqual(sal_rows, [(sal, t2, "present", hall), (sal, t5, "present", market)])
        for absent in (davi, docks, vault):
            self.assertFalse(any(r[0] == absent for r in rows))

        with self.store._connect() as db:
            ctx = encounter_context(db, [sal, davi, vault])
        self.assertIn(f"Sal Neri [{sal}]", ctx)
        self.assertIn("first turn 2, last turn 5 (2x)", ctx)
        self.assertIn("last at Market", ctx)
        self.assertNotIn("Davi", ctx)
        self.assertNotIn("Vault", ctx)

    def test_acquisitions_including_purchases_alias_match_and_no_edit_dupes(self):
        self._commit(StateChanges(location="Market"))
        self._commit(memory=NarratorMemoryProposals(
            new_entities=[
                EntityProposal(
                    temporary_id="new:book",
                    kind="item",
                    name="Notebook",
                    aliases=["Green book"],
                ),
            ],
        ))
        t3 = self._commit(StateChanges(
            purchases=[PurchaseProposal(
                cost=12,
                inventory=InventoryUpdate(trinkets_add=[TrinketItem(name="Green book", text="Page 1")]),
            )],
        ))
        # Editing/replacing an existing trinket is not a new acquisition.
        self._commit(StateChanges(
            inventory=InventoryUpdate(
                trinkets_remove=["Green book"],
                trinkets_add=[TrinketItem(name="Green book", text="Page 1\nPage 2")],
            ),
        ))
        t5 = self._commit(StateChanges(
            inventory=InventoryUpdate(
                weapons_add=[WeaponItem(name="Iron dagger", damage_range=8)],
                armor_add=[ArmorItem(name="Leather coat", armor_value=3)],
                consumables_add=[ConsumableItem(name="Salve", effect="heal_10")],
            ),
        ))
        # Removal does not record acquisition.
        self._commit(StateChanges(
            inventory=InventoryUpdate(consumables_remove=["Salve"]),
        ))

        book = self.store.resolve_alias("Notebook", kind="item")
        dagger = self.store.resolve_alias("Iron dagger", kind="item")
        coat = self.store.resolve_alias("Leather coat", kind="item")
        salve = self.store.resolve_alias("Salve", kind="item")
        market = self.store.resolve_alias("Market", kind="location")

        acq = [r for r in self._rows() if r[2] == "acquired"]
        self.assertEqual(
            acq,
            sorted([
                (book, t3, "acquired", market),
                (dagger, t5, "acquired", market),
                (coat, t5, "acquired", market),
                (salve, t5, "acquired", market),
            ], key=lambda r: (r[1], r[0], r[2])),
        )

    def test_explicit_typed_presence_of_other_objects_and_combat_creature(self):
        self._commit(StateChanges(location="Pier 4"))
        pier = self.store.resolve_alias("Pier 4", kind="location")

        t2 = self._commit(
            StateChanges(npcs=[
                NPCUpdate(id="ghost", name="Offstage Guard", location="Pier 4", present=False),
            ]),
            memory=NarratorMemoryProposals(
                new_entities=[
                    EntityProposal(temporary_id="new:hound", kind="creature", name="Mire Hound"),
                    EntityProposal(temporary_id="new:crate", kind="item", name="Sealed Crate"),
                    EntityProposal(temporary_id="new:guild", kind="faction", name="Harbor Watch"),
                    EntityProposal(temporary_id="new:other", kind="location", name="Far Docks"),
                    EntityProposal(temporary_id="new:far", kind="creature", name="Distant Drake"),
                ],
                relations=[
                    RelationProposal(action="establish", subject_ref="new:hound", relation="present at", object_ref=pier),
                    RelationProposal(action="establish", subject_ref="new:crate", relation="present at", object_ref=pier),
                    RelationProposal(action="establish", subject_ref="new:guild", relation="present at", object_ref=pier),
                    RelationProposal(action="establish", subject_ref="new:far", relation="present at", object_ref="new:other"),
                ],
            ),
        )
        t3 = self._commit(StateChanges(
            combat_triggered=True,
            encounters=[
                EnemyDescriptor(enemy_type="hound", name="Mire Hound", difficulty="easy", count=1, hp=10, armor=0, damage_range=3),
                EnemyDescriptor(enemy_type="bandit", name="Nameless Bandit", difficulty="easy", count=2, hp=8, armor=0, damage_range=2),
            ],
        ))

        hound = self.store.resolve_alias("Mire Hound", kind="creature")
        crate = self.store.resolve_alias("Sealed Crate", kind="item")
        guild = self.store.resolve_alias("Harbor Watch", kind="faction")
        drake = self.store.resolve_alias("Distant Drake", kind="creature")
        ghost = self.store.resolve_alias("Offstage Guard", kind="person")

        rows = self._rows()
        self.assertIn((hound, t2, "present", pier), rows)
        self.assertIn((crate, t2, "present", pier), rows)
        self.assertIn((guild, t2, "present", pier), rows)
        self.assertIn((hound, t3, "present", pier), rows)
        self.assertFalse(any(r[0] == drake for r in rows))
        self.assertFalse(any(r[0] == ghost for r in rows))
        # Disposable combat mob must not create a permanent entity.
        self.assertIsNone(self.store.resolve_alias("Nameless Bandit"))

    def test_idempotent_rerun_and_ambiguous_alias_does_not_guess(self):
        t1 = self._commit(StateChanges(location="Hall"))
        before = logs._state_to_dict(self.state)
        changes = StateChanges(npcs=[NPCUpdate(id="sal", name="Sal", present=True)])
        self.state.apply_state_changes(changes)
        after = logs._state_to_dict(self.state)
        accepted = _state_delta(before, after)
        sc = changes.model_dump(mode="json")
        t2 = self.store.commit_completed_turn(
            state_data=after, player_name="Ada", current_turn=self.state.session_turn,
            player_input="Hi", narrative="Hi", state_changes=sc, accepted_changes=accepted,
        )
        with self.store._connect() as db:
            record_encounters(self.store, db, t2, after, sc, accepted)
            record_encounters(self.store, db, t2, after, sc, accepted)
            db.commit()
        sal = self.store.resolve_alias("Sal", kind="person")
        self.assertEqual(len([r for r in self._rows() if r[0] == sal]), 1)

        # Seed two distinct person entities both named Alex.
        with self.store._connect() as db:
            db.execute(
                "INSERT INTO entities (id, kind, name, created_at) VALUES (?, 'person', 'Alex', '2026-01-01T00:00:00Z')",
                ("npc:" + "1" * 32,),
            )
            db.execute(
                "INSERT INTO entities (id, kind, name, created_at) VALUES (?, 'person', 'Alex', '2026-01-01T00:00:00Z')",
                ("npc:" + "2" * 32,),
            )
            db.commit()
        t3 = self._commit(StateChanges(npcs=[
            NPCUpdate(id="alex-one", name="Alex", present=True),
        ]))
        self.assertEqual([r for r in self._rows() if r[1] == t3], [])
        self.assertEqual(t1, 1)

    def test_old_save_readable_without_table_and_idempotent_init(self):
        self._commit(StateChanges(location="Hall"))
        hall = self.store.resolve_alias("Hall", kind="location")
        with self.store._connect() as db:
            db.execute("DROP TABLE entity_encounters")
            self.assertEqual(encounter_context(db, [hall]), "")
            initialize_encounters(db)
            initialize_encounters(db)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM entity_encounters").fetchone()[0], 0
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)

    def test_context_keeps_last_confirmed_place_and_avoids_n_plus_one(self):
        self._commit(StateChanges(location="Hall"))
        self._commit(StateChanges(npcs=[NPCUpdate(id="sal", name="Sal", present=True)]))
        # Encounter with unknown location preserves Hall as last confirmed place.
        self.state.location = "unknown"
        self.state.npcs["sal"].location = "unknown"
        self._commit(StateChanges(npcs=[NPCUpdate(id="sal", present=True)]))

        sal = self.store.resolve_alias("Sal", kind="person")
        hall = self.store.resolve_alias("Hall", kind="location")
        with self.store._connect() as db:
            ctx = encounter_context(db, [sal])
        self.assertIn("first turn 2, last turn 3 (2x)", ctx)
        self.assertIn("last at Hall", ctx)

        # Add more entities and verify encounter_context executes a single SQL query.
        extra_ids = [sal, hall]
        for i in range(6):
            self._commit(StateChanges(location=f"Room {i}"))
            extra_ids.append(self.store.resolve_alias(f"Room {i}", kind="location"))

        statements: list[str] = []
        with self.store._connect() as db:
            db.set_trace_callback(statements.append)
            ctx_all = encounter_context(db, extra_ids)
            db.set_trace_callback(None)
        self.assertEqual(len(statements), 1)
        self.assertIn(f"Sal [{sal}]", ctx_all)
        self.assertIn(f"Room 5 [{extra_ids[-1]}]", ctx_all)

    def test_empty_state_changes_fallback_uses_accepted_changes(self):
        t1 = self._commit(StateChanges(location="Hall"), pass_state_changes=False)
        t2 = self._commit(
            StateChanges(
                npcs=[NPCUpdate(id="sal", name="Sal", present=True)],
                purchases=[PurchaseProposal(
                    cost=5,
                    inventory=InventoryUpdate(trinkets_add=[TrinketItem(name="Compass")]),
                )],
            ),
            pass_state_changes=False,
        )
        hall = self.store.resolve_alias("Hall", kind="location")
        sal = self.store.resolve_alias("Sal", kind="person")
        compass = self.store.resolve_alias("Compass", kind="item")
        rows = self._rows()
        self.assertIn((hall, t1, "visited", None), rows)
        self.assertIn((sal, t2, "present", hall), rows)
        self.assertIn((compass, t2, "acquired", hall), rows)

    def test_transaction_rollback_discards_encounter_writes(self):
        t1 = self._commit(StateChanges(location="Hall"))
        before_rows = self._rows()
        before = logs._state_to_dict(self.state)
        changes = StateChanges(location="Cellar")
        self.state.apply_state_changes(changes)
        after = logs._state_to_dict(self.state)
        accepted = _state_delta(before, after)
        sc = changes.model_dump(mode="json")
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                """INSERT INTO turns (
                       turn_number, player_input, narrative, state_changes_json,
                       accepted_changes_json, created_at
                   ) VALUES (2, 'Go down', 'Stairs', '{}', '{}', '2026-01-01T00:00:00Z')"""
            )
            record_encounters(self.store, db, int(cur.lastrowid), after, sc, accepted)
            db.rollback()
        self.assertEqual(t1, 1)
        self.assertEqual(self._rows(), before_rows)
        self.assertIsNone(self.store.resolve_alias("Cellar", kind="location"))


if __name__ == "__main__":
    unittest.main()
