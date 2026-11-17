"""The suite's fighter (play.pick_cards): what it plays from a hand, with no server."""
import pytest

from qualitylab.spirescape import messages as m
from qualitylab.spirescape import play

pytestmark = [pytest.mark.unit, pytest.mark.area("combat")]

# Old Bram's kit as the server describes it (content/cards.csv's cost, damage, block and heal)
CARDS = {
    "bronze_arrows": m.CardDef(id="bronze_arrows", cost=1, damage=3),
    "bread": m.CardDef(id="bread", cost=1, heal=4),
    "bronze_axe": m.CardDef(id="bronze_axe", cost=2, damage=4),
    "hammer": m.CardDef(id="hammer", cost=2, damage=2),
}


class Client:
    def read(self, f):
        return f(type("State", (), {"cards": CARDS})())


def played(hp: int, hand: list[str], energy: int = 2, max_hp: int = 10) -> list[str]:
    cards = [m.CombatCardView(instance_id=i, def_id=d, count=1) for i, d in enumerate(hand)]
    snap = m.CombatSnapshot(player=m.CombatantView(hp=hp, max_hp=max_hp, energy=energy, hand=cards))
    return [hand[i] for i in play.pick_cards(Client(), snap)]


def test_a_hurt_fighter_eats_and_still_fires():
    # the losing fight of 2026-11-18 had this hand at 4 HP and swung the axe instead
    assert played(4, ["bronze_axe", "bread", "hammer", "bronze_arrows", "bread"]) == ["bread", "bronze_arrows"]
    assert played(2, ["bronze_axe", "bread", "hammer", "bronze_arrows", "bread"]) == ["bread", "bread"]


@pytest.mark.parametrize("hp", [10, 7])
def test_food_is_kept_while_some_of_its_healing_would_be_wasted(hp):
    assert played(hp, ["bread", "bronze_arrows", "hammer"]) == ["bronze_arrows"]


def test_without_arrows_it_swings_what_it_can_afford():
    assert played(10, ["bread", "hammer", "bronze_axe"]) in (["hammer"], ["bronze_axe"])
