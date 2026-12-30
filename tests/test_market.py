"""Paid streams on Base (satorineuron/market.py), the browser neuron's
src/neuron/market.test.js in Python: a seller and a buyer, each its own market,
over a fake relay (what one sends is handed to the other) and a fake of the
channel contract with the real voucher and binding signatures: the listing,
the channel accepted from the chain, deliveries to paying buyers only,
vouchers checked, the daily settle, stop and the refund after the grace
period; forged channels, bindings and vouchers refused."""
import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("web3")

from eth_account import Account  # noqa: E402

from satorilib.chain.channels import (  # noqa: E402
    ADDRESS, CLOSE_GRACE_S, PERMIT_S, ChannelError, channel_id_of, new_salt, sign_binding, sign_voucher,
    verify_voucher)
from satorilib.satori_nostr.models import (  # noqa: E402
    DatastreamObservation, InboundPayment, InboundSubscription, PaymentNotification, SubscriptionAnnouncement)

_spec = importlib.util.spec_from_file_location(
    '_t_market', Path(__file__).parent.parent / 'neuron-lite' / 'satorineuron' / 'market.py')
mk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mk)

CHAIN = 84532
TOKEN = '0x4dee947383d5C9c8E421F55Fe3518a29324aE469'
S_NOSTR, B_NOSTR, X_NOSTR = '5' * 64, '6' * 64, '7' * 64  # the pubkeys (x-only hex) as the markets see them
S_ID, B_ID, X_ID = '0x' + '11' * 32, '0x' + '22' * 32, '0x' + '33' * 32
S_WALLET, B_WALLET = '0x' + '44' * 32, '0x' + '55' * 32
addr = lambda key: Account.from_key(key).address
STREAM = 'walk_pred'
SAT = mk.SAT
PRICE = 1000 * SAT  # 1000 satoshis: 0.00001 SATORI


class FakeChannels:
    """The contract, held in memory, behind satorilib's PaymentChannels API, with the real voucher check."""

    def __init__(self, clock):
        self.map, self.calls, self.refuse, self.clock, self.n = {}, [], None, clock, 0

    def open_channel(self, wallet_key, alias_address, payee, deposit, salt=None):
        self.calls.append('open')
        if self.refuse:
            raise self.refuse
        self.n += 1
        cid = channel_id_of(addr(wallet_key), payee, TOKEN, alias_address, salt or new_salt())
        self.map[cid] = {'id': cid, 'payer': addr(wallet_key), 'payee': payee, 'token': TOKEN, 'signer': alias_address,
                         'deposit': deposit, 'settled': 0, 'close_requested_at': None, 'closed': False, 'grace_ends_at': None}
        return {'id': cid, 'hash': f'0xopen{self.n}', 'permit': True}

    def read_channel(self, cid):
        c = self.map.get(cid)
        return dict(c) if c else None

    def settle_many(self, alias_key, entries):
        self.calls.append(('settle_many', len(entries)))
        settled = []
        for e in entries:
            c = self.map[e['id']]
            ok = verify_voucher(c['signer'], e['signature'], CHAIN, e['id'], e['cumulative'])
            target = min(e['cumulative'], c['deposit'])
            if not ok or c['closed'] or target <= c['settled']:
                continue
            c['settled'] = target
            settled.append({'id': e['id'], 'cumulative': e['cumulative'], 'paid': 0, 'settled': target})
        return {'hash': '0xsettle', 'settled': settled, 'skipped': []}

    def request_close(self, alias_key, cid):
        self.calls.append('request_close')
        c = self.map[cid]
        c['close_requested_at'] = c['close_requested_at'] or self.clock[0]
        c['grace_ends_at'] = c['close_requested_at'] + CLOSE_GRACE_S

    def withdraw(self, alias_key, cid):
        c = self.map[cid]
        if self.clock[0] < c['grace_ends_at']:
            raise ChannelError("The 7-day grace period after the close request hasn't ended yet.", reason='CloseNotReady')
        self.calls.append('withdraw')
        c['closed'] = True

    def chain_time(self):
        return self.clock[0]


class MemoryDb:
    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value


# what the buyer finds listed of the stream beside its price and market
LISTED = {'name': 'Predictions for Walk', 'description': 'each step', 'cadence_seconds': 60, 'encrypted': True,
          'tags': ['walk', 'steps'], 'relay_url': 'ws://seller'}


class Relay:
    """What each market sends, in order; deliver() answers whether a relay took it."""

    def __init__(self, author):
        self.author, self.sent, self.kept, self.takes = author, [], [], True

    async def subscription(self, provider, stream, payment_channel):
        self.sent.append(('subscription', provider, stream, payment_channel))

    async def keep_subscribed(self, provider, stream, bought, price):
        self.kept.append((provider, stream, bought, price))

    async def unsubscribe(self, provider, stream):
        self.sent.append(('unsubscribe', provider, stream))

    async def payment(self, provider, stream, seq, amount_sats, voucher):
        self.sent.append(('payment', provider, stream, seq, amount_sats, voucher))

    async def deliver(self, observation, buyer):
        self.sent.append(('deliver', observation, buyer))
        return self.takes


def run(coro):
    return asyncio.run(coro)


class World:
    def __init__(self):
        self.clock = [1_792_100_000]
        self.chain = FakeChannels(self.clock)
        self.prices = {}
        self.wallet_open = True
        self.sdb, self.bdb = MemoryDb(), MemoryDb()
        self.srelay, self.brelay = Relay(S_NOSTR), Relay(B_NOSTR)
        self.seller, self.buyer = self.make('s'), self.make('b')

    def make(self, who, db=None):
        s = who == 's'
        return mk.Market(
            db=db or (self.sdb if s else self.bdb), nostr_pubkey=S_NOSTR if s else B_NOSTR,
            alias_key=lambda: S_ID if s else B_ID, wallet_address=lambda: addr(S_WALLET if s else B_WALLET),
            chain=lambda: self.chain, send=self.srelay if s else self.brelay, chain_id=CHAIN, contract=ADDRESS,
            token=TOKEN, prices=lambda: dict(self.prices) if s else {}, now=lambda: self.clock[0])

    def entry(self, listing='default'):
        """The seller's listing as the buyer finds it: its catalog entry (Lite's discovered stream dict)."""
        listing = self.seller.listing(STREAM) if listing == 'default' else listing
        return {'stream_name': STREAM, 'nostr_pubkey': S_NOSTR, **LISTED,
                'price_per_obs': (listing or {}).get('price_per_obs', 0),
                'metadata': {'source_stream_name': 'walk', 'market': (listing or {}).get('market')}}

    def last(self, relay, kind):
        return [x for x in relay.sent if x[0] == kind][-1]

    async def subscription_to_seller(self, item=None, author=B_NOSTR):
        _, provider, stream, pc = item or self.last(self.brelay, 'subscription')
        await self.seller.on_subscription(InboundSubscription(
            subscription=SubscriptionAnnouncement(subscriber_pubkey=author, stream_name=stream, nostr_pubkey=provider,
                                                  timestamp=self.clock[0], payment_channel=pc),
            unsubscribe=False, event_id='e'))

    async def payment_to_seller(self, item, author=B_NOSTR):
        _, provider, stream, seq, amount, voucher = item
        await self.seller.on_payment(InboundPayment(payment=PaymentNotification(
            from_pubkey=author, to_pubkey=provider, stream_name=stream, seq_num=seq, amount_sats=amount,
            timestamp=self.clock[0], voucher=voucher), event_id='p'))

    async def observe(self, seq, value=None, pay=True):
        """One observation of the seller's stream, delivered and (when the buyer gets it) paid; the payment
        handed to the seller. → (deliveries, payments)"""
        before_s, before_b = len(self.srelay.sent), len(self.brelay.sent)
        obs = DatastreamObservation(stream_name=STREAM, timestamp=self.clock[0], value=value or str(100 + seq), seq_num=seq)
        await self.seller.deliver(obs)
        out = [x for x in self.srelay.sent[before_s:] if x[0] == 'deliver' and self.srelay.takes]
        for _, o, buyer in out:
            if buyer == B_NOSTR:
                await self.buyer.received(S_NOSTR, o.stream_name, o.seq_num)
        payments = [x for x in self.brelay.sent[before_b:] if x[0] == 'payment']
        if pay:
            for p in payments:
                await self.payment_to_seller(p)
        self.clock[0] += 60
        return out, payments

    def sale(self):
        return list(json.loads(self.sdb.kv['market'])['sales'].values())[0]

    async def bought(self, deposit=5 * PRICE):
        self.prices[STREAM] = 1000
        v = await self.buyer.buy(self.entry(), deposit, wallet_key=B_WALLET)
        await self.subscription_to_seller()
        return v


@pytest.fixture
def w():
    world = World()
    run(world.seller.load())
    run(world.buyer.load())
    return world


# ── pieces ─────────────────────────────────────────────────────────────

def test_a_listing_is_lites_price_per_obs_on_this_chains_satori_contract():
    m = {'chain': CHAIN, 'contract': ADDRESS, 'token': TOKEN, 'payee': addr(S_WALLET)}
    of = lambda e: mk.listing_of(e, CHAIN, ADDRESS, TOKEN)
    assert of({'price_per_obs': 1000, 'metadata': {'market': m}}) == {**m, 'price': 1000 * SAT}
    for bad in [{'chain': 8453}, {'contract': '0x' + '1' * 40}, {'token': '0x' + '2' * 40}, {'payee': 'nope'}]:
        assert of({'price_per_obs': 1000, 'metadata': {'market': {**m, **bad}}}) is None, bad
    for sats in [0, -5, 1.5, '1000', 2 ** 53, None, True]:
        assert of({'price_per_obs': sats, 'metadata': {'market': m}}) is None, sats
    assert of({'price_per_obs': 1000, 'metadata': None}) is None


def test_deliverable_the_first_free_then_while_the_voucher_covers_every_one_delivered_and_the_deposit_one_more():
    s = {'base': 0, 'delivered': 0, 'price': 10, 'cumulative': 0, 'deposit': 30, 'closing': False}
    assert mk.deliverable(s)
    assert not mk.deliverable({**s, 'delivered': 1})
    assert mk.deliverable({**s, 'delivered': 1, 'cumulative': 10})
    assert not mk.deliverable({**s, 'delivered': 3, 'cumulative': 30})  # the deposit is spent
    assert not mk.deliverable({**s, 'closing': True})
    assert mk.deliverable({**s, 'base': 50, 'cumulative': 50, 'deposit': 60})  # accepted with 50 settled


# ── selling and buying ─────────────────────────────────────────────────

def test_the_listing_the_wallet_paid_satori_the_satori_contract_free_again_none(w):
    w.prices[STREAM] = 1000
    assert w.seller.listing(STREAM) == {'price_per_obs': 1000, 'market': {
        'chain': CHAIN, 'contract': ADDRESS, 'token': TOKEN, 'payee': addr(S_WALLET)}}
    assert w.seller.status()['selling'] == [{'stream': STREAM, 'price': '0.00001', 'buyers': []}]
    w.prices[STREAM] = 0
    assert w.seller.listing(STREAM) is None


def test_buy_the_wallet_opens_a_channel_the_34602_names_it_with_the_binding_the_seller_accepts_it_from_the_chain(w):
    v = run(w.bought())
    assert {k: v[k] for k in ('pubkey', 'stream', 'price', 'deposit', 'paid', 'status')} == {
        'pubkey': S_NOSTR, 'stream': STREAM, 'price': '0.00001', 'deposit': '0.00005', 'paid': '0', 'status': 'open'}
    ch = w.chain.map[v['channel']]
    assert (ch['payer'], ch['payee'], ch['signer'], ch['deposit']) == (addr(B_WALLET), addr(S_WALLET), addr(B_ID), 5 * PRICE)
    _, provider, stream, pc = w.last(w.brelay, 'subscription')
    assert (provider, stream) == (S_NOSTR, STREAM)
    assert {k: pc[k] for k in ('chain', 'contract', 'id')} == {'chain': CHAIN, 'contract': ADDRESS, 'id': v['channel']}
    assert pc['binding'] == sign_binding(B_ID, v['channel'], B_NOSTR)
    assert w.seller.status()['selling'][0]['buyers'] == [{'pubkey': B_NOSTR, 'channel': v['channel'], 'delivered': 0,
                                                          'paid': '0', 'settled': '0', 'deposit': '0.00005', 'closing': False}]
    assert w.buyer.payment_channel(S_NOSTR, STREAM) == pc  # the same, for Lite's re-subscribe
    # again while it is open: the same channel, nothing opened
    assert run(w.buyer.buy(w.entry(), 5 * PRICE, wallet_key=B_WALLET))['channel'] == v['channel']
    assert w.chain.calls.count('open') == 1


def test_each_observation_to_the_buyer_the_first_free_each_one_received_paid_with_the_next_cumulative_voucher(w):
    v = run(w.bought())
    out, payments = run(w.observe(1, '101.5'))
    assert [(x[1].value, x[2]) for x in out] == [('101.5', B_NOSTR)]
    [(_, provider, stream, seq, amount, voucher)] = payments
    assert (provider, stream, seq, amount) == (S_NOSTR, STREAM, 2, 1000)  # Lite's 34603 for seq + 1, the price in sats
    assert voucher['channel'] == v['channel'] and voucher['cumulative'] == str(PRICE)
    assert verify_voucher(addr(B_ID), voucher['signature'], CHAIN, v['channel'], PRICE)
    for k in range(2, 5):
        assert len(run(w.observe(k))[0]) == 1
    b = w.seller.status()['selling'][0]['buyers'][0]
    assert (b['delivered'], b['paid']) == (4, '0.00004')
    bought = w.buyer.status()['bought'][0]
    assert (bought['paid'], bought['left'], bought['received']) == ('0.00004', '0.00001', 4)
    # a delivery seen again (a relay replays it) is not paid twice
    assert run(w.buyer.received(S_NOSTR, STREAM, 1)) is None
    assert w.buyer.status()['bought'][0]['paid'] == '0.00004'


def test_a_buyer_that_doesnt_pay_gets_nothing_more_the_deposits_end_stops_the_seller_and_the_buyer_alike(w):
    run(w.bought(3 * PRICE))
    run(w.observe(1, '1', pay=False))
    assert run(w.observe(2))[0] == []  # the voucher for 1 never came
    run(w.payment_to_seller(w.last(w.brelay, 'payment')))  # it comes late
    assert len(run(w.observe(3))[0]) == 1
    assert len(run(w.observe(4))[0]) == 1
    assert w.buyer.status()['bought'][0]['left'] == '0'
    assert run(w.observe(5))[0] == []  # 3 delivered and paid: the deposit holds no fourth


def test_a_relay_that_took_no_delivery_not_owed_so_the_next_one_still_goes(w):
    run(w.bought())
    w.srelay.takes = False
    run(w.observe(1))
    assert w.sale()['delivered'] == 0
    w.srelay.takes = True
    assert len(run(w.observe(2))[0]) == 1


def test_forgeries_refused(w):
    w.prices[STREAM] = 1000
    v = run(w.buyer.buy(w.entry(), 5 * PRICE, wallet_key=B_WALLET))
    sub = w.last(w.brelay, 'subscription')
    pc = sub[3]
    run(w.subscription_to_seller(sub, author=X_NOSTR))  # the buyer's channel claimed by another Nostr key
    run(w.subscription_to_seller(('subscription', S_NOSTR, STREAM,
                                  {**pc, 'binding': sign_binding(X_ID, v['channel'], X_NOSTR)}), author=X_NOSTR))
    assert w.seller.status()['selling'][0]['buyers'] == []
    # a channel paying someone else
    other = w.chain.open_channel(B_WALLET, addr(B_ID), addr(X_ID), 5 * PRICE)
    run(w.subscription_to_seller(('subscription', S_NOSTR, STREAM,
                                  {**pc, 'id': other['id'], 'binding': sign_binding(B_ID, other['id'], B_NOSTR)})))
    # another chain or contract
    run(w.subscription_to_seller(('subscription', S_NOSTR, STREAM, {**pc, 'chain': 8453})))
    run(w.subscription_to_seller(('subscription', S_NOSTR, STREAM, {**pc, 'contract': '0x' + '9' * 40})))
    assert w.seller.status()['selling'][0]['buyers'] == []
    # a closing channel
    w.chain.map[v['channel']]['close_requested_at'] = w.clock[0]
    run(w.subscription_to_seller(sub))
    assert w.seller.status()['selling'][0]['buyers'] == []
    w.chain.map[v['channel']]['close_requested_at'] = None
    # the real one
    run(w.subscription_to_seller(sub))
    assert len(w.seller.status()['selling'][0]['buyers']) == 1
    run(w.observe(1, '1', pay=False))

    def pay(voucher, author=B_NOSTR):
        run(w.payment_to_seller(('payment', S_NOSTR, STREAM, 2, 1000, voucher), author=author))

    def voucher(key, cumulative):
        return {'channel': v['channel'], 'cumulative': str(cumulative),
                'signature': sign_voucher(key, CHAIN, v['channel'], cumulative)}

    pay(voucher(X_ID, PRICE))  # not the channel's signer
    pay(voucher(B_ID, 9 * PRICE))  # past the deposit
    pay(voucher(B_ID, PRICE), author=X_NOSTR)  # from another Nostr key
    pay({**voucher(B_ID, PRICE), 'cumulative': 'lots'})
    assert w.sale()['cumulative'] == 0
    pay(voucher(B_ID, PRICE))
    assert w.sale()['cumulative'] == PRICE
    pay(voucher(B_ID, PRICE))  # no rise
    pay({**voucher(B_ID, 2 * PRICE), 'signature': '0x' + '1' * 130})
    assert w.sale()['cumulative'] == PRICE


def test_the_pass_settles_at_most_once_a_day_a_close_request_stops_deliveries_settled_in_the_next_daily_settle(w):
    settles = lambda: len([c for c in w.chain.calls if c[0] == 'settle_many'])
    v = run(w.bought())
    run(w.observe(1))
    run(w.observe(2))
    run(w.seller.pass_())
    assert w.chain.map[v['channel']]['settled'] == 2 * PRICE
    assert w.seller.status()['selling'][0]['buyers'][0]['settled'] == '0.00002'
    run(w.observe(3))
    w.clock[0] += 3600  # an hour later: something due, but no transaction until a day has passed
    run(w.seller.pass_())
    assert (settles(), w.chain.map[v['channel']]['settled']) == (1, 2 * PRICE)
    w.chain.map[v['channel']]['close_requested_at'] = w.clock[0]  # asked on chain: no more deliveries, still owed
    run(w.seller.pass_())
    assert run(w.observe(4))[0] == []
    assert len(w.seller.status()['selling'][0]['buyers']) == 1
    w.clock[0] += mk.SETTLE_EVERY_S
    run(w.seller.pass_())
    assert (settles(), w.chain.map[v['channel']]['settled']) == (2, 3 * PRICE)
    assert w.seller.status()['selling'][0]['buyers'] == []  # nothing more due: it goes
    w.clock[0] += mk.SETTLE_EVERY_S
    run(w.seller.pass_())
    assert settles() == 2  # nothing due: no transaction


def test_stop_the_alias_asks_to_close_lites_unsubscribe_the_refund_after_the_grace_period_in_the_pass(w):
    v = run(w.bought())
    run(w.observe(1))
    run(w.observe(2))
    s = run(w.buyer.stop(S_NOSTR, STREAM))
    assert (s['status'], s['close_at'], s['paid']) == ('closing', w.clock[0] + CLOSE_GRACE_S, '0.00002')
    assert w.last(w.brelay, 'unsubscribe') == ('unsubscribe', S_NOSTR, STREAM)
    assert w.buyer.payment_channel(S_NOSTR, STREAM) is None
    run(w.seller.on_subscription(InboundSubscription(subscription=SubscriptionAnnouncement(
        subscriber_pubkey=B_NOSTR, stream_name=STREAM, nostr_pubkey=S_NOSTR, timestamp=w.clock[0]),
        unsubscribe=True, event_id='u')))
    assert w.seller.status()['selling'][0]['buyers'][0]['closing'] is True
    assert run(w.observe(3))[0] == []
    run(w.seller.pass_())  # the first settle: due at once
    assert w.chain.map[v['channel']]['settled'] == 2 * PRICE
    assert w.seller.status()['selling'][0]['buyers'] == []
    with pytest.raises(mk.MarketError, match='Not buying'):
        run(w.buyer.stop(S_NOSTR, STREAM))
    run(w.buyer.pass_())  # the grace period runs: nothing
    assert 'withdraw' not in w.chain.calls
    assert w.buyer.status()['bought'][0]['status'] == 'closing'
    w.clock[0] += CLOSE_GRACE_S
    run(w.buyer.pass_())
    assert 'withdraw' in w.chain.calls
    assert w.buyer.status()['bought'] == []  # refunded to the wallet


def test_buy_again_after_a_stop_a_new_channel_the_seller_closes_the_old_one_and_serves_the_new(w):
    v1 = run(w.bought())
    run(w.observe(1))
    run(w.buyer.stop(S_NOSTR, STREAM))
    v2 = run(w.buyer.buy(w.entry(), 5 * PRICE, wallet_key=B_WALLET))
    assert v2['channel'] != v1['channel']
    run(w.subscription_to_seller())
    assert [(b['channel'], b['closing']) for b in w.seller.status()['selling'][0]['buyers']] == [
        (v1['channel'], True), (v2['channel'], False)]
    run(w.seller.pass_())
    assert [b['channel'] for b in w.seller.status()['selling'][0]['buyers']] == [v2['channel']]
    assert w.chain.map[v1['channel']]['settled'] == PRICE
    assert [b['status'] for b in w.buyer.status()['bought']] == ['closing', 'open']


def test_what_cant_buy_in_plain_words_nothing_kept(w):
    w.prices[STREAM] = 1000
    with pytest.raises(mk.MarketError, match='Unlock the wallet first'):
        run(w.buyer.buy(w.entry(), 5 * PRICE, wallet_key=None))
    with pytest.raises(mk.MarketError, match='not for sale on the Satori contract'):
        run(w.buyer.buy(w.entry(None), 5 * PRICE, wallet_key=B_WALLET))
    with pytest.raises(mk.MarketError, match='at least one observation'):
        run(w.buyer.buy(w.entry(), PRICE - 1, wallet_key=B_WALLET))
    w.chain.refuse = ChannelError('Not enough SATORI in the wallet.', reason='ERC20InsufficientBalance')
    with pytest.raises(mk.MarketError, match='Not enough SATORI in the wallet.'):
        run(w.buyer.buy(w.entry(), 5 * PRICE, wallet_key=B_WALLET))
    assert w.buyer.status()['bought'] == []
    assert [x for x in w.brelay.sent if x[0] == 'subscription'] == []
    # the default deposit: 100 observations
    w.chain.refuse = None
    assert mk.DEPOSIT_OBS == 100
    assert run(w.buyer.buy(w.entry(), wallet_key=B_WALLET))['deposit'] == '0.001'  # 100 × 1000 satoshis


def test_kept_a_reload_has_the_buyers_and_what_each_paid_and_what_we_buy(w):
    v = run(w.bought())
    run(w.observe(1))
    s2, b2 = w.make('s'), w.make('b')
    run(s2.load())
    run(b2.load())
    b = s2.status()['selling'][0]['buyers'][0]
    assert (b['channel'], b['delivered'], b['paid']) == (v['channel'], 1, '0.00001')
    bought = b2.status()['bought'][0]
    assert (bought['channel'], bought['paid'], bought['received']) == (v['channel'], '0.00001', 1)


# ── a Buy whose outcome is not known ───────────────────────────────────

def unknown(text='not in the chain after 120 seconds'):
    e = ChannelError(text)
    e.tx_hash = '0x' + 'ab' * 32
    return e


def lose_receipt(w, mined=True, error=None):
    """The next open is sent but its outcome is not heard (`mined`: it is on chain all the same).
    → the call to put back, and what was on the way"""
    real, held = w.chain.open_channel, []

    def late(*a, **k):
        held.append((a, k))
        if mined:
            real(*a, **k)
        raise error or unknown()

    w.chain.open_channel = late
    return real, held


def buy(w, deposit=5 * PRICE):
    return w.buyer.buy(w.entry(), deposit, wallet_key=B_WALLET)


def saved_buys(w):
    return list(json.loads(w.bdb.kv['market'])['buys'].values())


def subscriptions(w):
    return [x for x in w.brelay.sent if x[0] == 'subscription']


def test_a_buy_sent_but_not_heard_of_is_kept_and_the_next_buy_adopts_it_no_second_deposit(w):
    w.prices[STREAM] = 1000
    real, _ = lose_receipt(w)
    with pytest.raises(mk.MarketError, match='not in the chain'):
        run(buy(w))
    [kept] = saved_buys(w)
    assert (kept['status'], kept['deposit'], kept['price']) == ('opening', 5 * PRICE, PRICE)
    assert kept['channel'] in w.chain.map
    assert not w.buyer.buying(S_NOSTR, STREAM) and w.buyer.payment_channel(S_NOSTR, STREAM) is None
    assert run(w.buyer.received(S_NOSTR, STREAM, 1)) is None
    with pytest.raises(mk.MarketError, match='Not buying'):
        run(w.buyer.stop(S_NOSTR, STREAM))
    w.chain.open_channel = real
    again = w.make('b')  # after a restart
    run(again.load())
    v = run(again.buy(w.entry(), 5 * PRICE, wallet_key=B_WALLET))
    assert (v['channel'], v['status']) == (kept['channel'], 'open')
    assert len(w.chain.map) == 1 and w.chain.calls.count('open') == 1
    assert [x[3]['id'] for x in subscriptions(w)] == [kept['channel']]
    assert saved_buys(w)[0]['status'] == 'open'


def test_an_opening_buy_not_on_chain_refuses_until_its_permit_is_over_then_the_buy_goes_on(w):
    w.prices[STREAM] = 1000
    real, _ = lose_receipt(w, mined=False)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    w.chain.open_channel = real
    first = saved_buys(w)[0]['channel']
    w.clock[0] += PERMIT_S
    with pytest.raises(mk.MarketError, match='may still go through'):
        run(buy(w))
    run(w.buyer.pass_())
    assert [b['channel'] for b in saved_buys(w)] == [first] and w.chain.map == {}
    w.clock[0] += mk.OPENING_KEEP_S
    w.chain.chain_time = lambda: w.clock[0] - mk.OPENING_KEEP_S  # a node that is behind drops nothing
    with pytest.raises(mk.MarketError, match='may still go through'):
        run(buy(w))
    del w.chain.chain_time
    v = run(buy(w))
    assert v['status'] == 'open' and v['channel'] != first
    assert [b['channel'] for b in saved_buys(w)] == [v['channel']] and len(w.chain.map) == 1


def test_a_read_that_fails_never_buys(w):
    w.prices[STREAM] = 1000
    real, _ = lose_receipt(w, mined=False)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    w.chain.open_channel = real
    w.clock[0] += 10 * mk.OPENING_KEEP_S

    def down(cid):
        raise ChannelError('the node is down')

    w.chain.read_channel = down
    with pytest.raises(mk.MarketError, match='nothing was sent.*the node is down'):
        run(buy(w))
    run(w.buyer.pass_())
    assert w.buyer.last_error == 'the node is down'
    assert [b['status'] for b in saved_buys(w)] == ['opening'] and w.chain.calls.count('open') == 0


def test_the_pass_adopts_an_opening_buy_found_on_chain(w):
    w.prices[STREAM] = 1000
    lose_receipt(w)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    run(w.buyer.pass_())
    [b] = saved_buys(w)
    assert b['status'] == 'open' and w.buyer.last_error is None
    assert [x[3]['id'] for x in subscriptions(w)] == [b['channel']]


def test_an_adopted_buy_is_kept_among_the_subscriptions(w):
    w.prices[STREAM] = 1000
    lose_receipt(w)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    assert w.brelay.kept == []
    run(w.buyer.pass_())
    kept = (S_NOSTR, STREAM, {**LISTED, 'metadata': w.entry()['metadata']}, 1000)
    assert w.brelay.kept[-1] == kept
    run(w.subscription_to_seller())
    run(w.observe(1))
    del w.brelay.kept[:]
    run(w.buyer.pass_())  # and each pass after, a buy that is delivered too
    assert w.brelay.kept == [kept]
    run(w.buyer.stop(S_NOSTR, STREAM))
    del w.brelay.kept[:]
    run(w.buyer.pass_())
    assert w.brelay.kept == []  # one that is stopped is not brought back


def test_a_buy_adopted_after_a_restart_is_kept_with_what_was_listed_when_it_was_bought(w):
    w.prices[STREAM] = 1000
    lose_receipt(w)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    again = w.make('b')  # after a restart
    run(again.load())
    run(again.pass_())
    [(_, _, bought, _)] = w.brelay.kept
    assert bought == {**LISTED, 'metadata': w.entry()['metadata']}


def test_a_buy_saved_before_the_listing_was_kept_is_looked_after_too(w):
    run(w.bought())
    [b] = w.buyer.m['buys'].values()
    del b['listed']
    run(w.buyer.pass_())
    assert w.brelay.kept == [(S_NOSTR, STREAM, {'name': 'Predictions for Walk'}, 1000)]


def test_a_buy_stopped_while_the_pass_looks_after_it_is_not_subscribed_again(w):
    run(w.bought())

    async def stopped_now(*a):
        await w.buyer.stop(S_NOSTR, STREAM)

    w.brelay.keep_subscribed = stopped_now
    run(w.buyer.pass_())
    assert [x[0] for x in w.brelay.sent] == ['subscription', 'unsubscribe']


def test_the_subscription_is_sent_again_until_something_is_received(w):
    run(w.bought())
    [first] = subscriptions(w)
    w.seller.m['sales'].clear()  # the seller never got it
    run(w.buyer.pass_())
    assert subscriptions(w) == [first, first]
    run(w.subscription_to_seller())
    run(w.observe(1))
    run(w.buyer.pass_())
    assert len(subscriptions(w)) == 2 and len(payments(w)) == 2  # from now on the voucher


def test_an_adopted_buy_whose_subscription_fails_to_send_is_sent_again(w):
    w.prices[STREAM] = 1000
    lose_receipt(w)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    real = w.brelay.subscription

    async def down(*a):
        raise RuntimeError('no relay')

    w.brelay.subscription = down
    run(w.buyer.pass_())
    assert saved_buys(w)[0]['status'] == 'open' and w.buyer.last_error is None and subscriptions(w) == []
    w.brelay.subscription = real
    run(w.buyer.pass_())
    assert len(subscriptions(w)) == 1


def test_the_pass_drops_an_opening_buy_too_old_and_not_on_chain(w):
    w.prices[STREAM] = 1000
    lose_receipt(w, mined=False)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    w.clock[0] += mk.OPENING_KEEP_S + 1
    run(w.buyer.pass_())
    assert saved_buys(w) == []


def test_the_process_stopping_during_a_buy_leaves_the_entry(w):
    w.prices[STREAM] = 1000
    real, _ = lose_receipt(w, error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run(buy(w))
    assert [b['status'] for b in saved_buys(w)] == ['opening']


def test_the_buy_is_saved_before_the_transaction_is_sent_and_nothing_is_sent_when_it_cant_be(w):
    w.prices[STREAM] = 1000
    real, seen = w.chain.open_channel, []

    def opening(*a, **k):
        seen.append(saved_buys(w))
        return real(*a, **k)

    w.chain.open_channel = opening
    v = run(buy(w))
    assert [(b['status'], b['channel']) for b in seen[0]] == [('opening', v['channel'])]
    other = {**w.entry(), 'stream_name': 'other'}

    def full(key, value):
        raise OSError('disk full')

    w.bdb.set_meta = full
    with pytest.raises(OSError):
        run(w.buyer.buy(other, 5 * PRICE, wallet_key=B_WALLET))
    assert [b['stream'] for b in w.buyer.status()['bought']] == [STREAM] and len(seen) == 1


def test_two_buys_at_once_open_one_channel(w):
    w.prices[STREAM] = 1000

    async def both():
        return await asyncio.gather(buy(w), buy(w), return_exceptions=True)

    a, b = run(both())
    assert a['status'] == 'open' and w.chain.calls.count('open') == 1
    # the second asks the chain for the first's channel while the first opens it, in a thread: asked before it is
    # there, the second is told to wait; after, it is given that channel
    if isinstance(b, dict):
        assert b['channel'] == a['channel']
    else:
        assert 'may still go through' in str(b)


def test_two_buys_at_once_over_an_expired_opening_one_open_one_channel(w):
    w.prices[STREAM] = 1000
    real, _ = lose_receipt(w, mined=False)
    with pytest.raises(mk.MarketError):
        run(buy(w))
    w.chain.open_channel = real
    w.clock[0] += mk.OPENING_KEEP_S + 1

    async def both():
        return await asyncio.gather(buy(w), buy(w), return_exceptions=True)

    run(both())
    assert w.chain.calls.count('open') == 1 and len(saved_buys(w)) == 1


def test_a_closing_buy_and_a_failed_one_do_not_block_a_buy(w):
    run(w.bought())
    run(w.buyer.stop(S_NOSTR, STREAM))
    w.chain.refuse = ChannelError('Not enough SATORI in the wallet.')
    with pytest.raises(mk.MarketError, match='Not enough'):
        run(buy(w))
    assert [b['status'] for b in saved_buys(w)] == ['closing']
    w.chain.refuse = None
    assert run(buy(w))['status'] == 'open'


# ── a voucher that was lost ────────────────────────────────────────────

def payments(w):
    return [x for x in w.brelay.sent if x[0] == 'payment']


def test_the_pass_sends_the_newest_voucher_again_so_a_lost_one_doesnt_stop_the_deliveries(w):
    run(w.bought())
    run(w.observe(1, pay=False))  # the voucher is lost
    assert run(w.observe(2))[0] == []
    buyer = w.make('b')  # after a restart
    run(buyer.load())
    run(buyer.pass_())
    lost, again = payments(w)
    assert again == lost and buyer.last_error is None
    run(w.payment_to_seller(again))
    assert w.sale()['cumulative'] == PRICE
    run(w.payment_to_seller(again))  # no rise: not paid twice
    assert w.sale()['cumulative'] == PRICE
    assert len(run(w.observe(3))[0]) == 1


def test_the_pass_sends_no_voucher_before_one_is_owed_nor_one_that_is_not_saved(w):
    run(w.bought())
    run(w.buyer.pass_())
    assert payments(w) == []
    run(w.observe(1))
    del w.brelay.sent[:]

    def full(key, value):
        raise OSError('disk full')

    real, w.bdb.set_meta = w.bdb.set_meta, full
    with pytest.raises(OSError):
        run(w.buyer.received(S_NOSTR, STREAM, 2))  # signed, not saved
    run(w.buyer.pass_())
    assert payments(w) == []
    w.bdb.set_meta = real
    run(w.buyer.pass_())
    [p] = payments(w)
    assert p[5]['cumulative'] == str(2 * PRICE) and saved_buys(w)[0]['cumulative'] == 2 * PRICE


def test_a_voucher_sent_again_is_the_newest_when_it_is_sent(w):
    run(w.bought())
    run(w.observe(1))
    [b] = w.buyer.m['buys'].values()
    other = {**b, 'channel': '0x' + 'ee' * 32, 'stream': 'other'}
    w.buyer.m['buys'] = {other['channel']: other, b['channel']: b}
    del w.brelay.sent[:]
    send = w.brelay.payment

    async def slow(provider, stream, *a):
        if stream == 'other':  # while it is sent the other stream is delivered and paid
            await w.buyer.received(S_NOSTR, STREAM, 2)
        await send(provider, stream, *a)

    w.brelay.payment = slow
    run(w.buyer.pass_())
    assert [p[5]['cumulative'] for p in payments(w) if p[2] == STREAM] == [str(2 * PRICE)] * 2


def test_a_voucher_that_fails_to_send_does_not_stop_the_pass(w):
    run(w.bought())
    run(w.observe(1))

    async def down(*a):
        raise RuntimeError('no relay')

    w.brelay.payment = down
    run(w.buyer.stop(S_NOSTR, STREAM))
    run(buy(w))
    run(w.buyer.received(S_NOSTR, STREAM, 7))
    w.clock[0] += CLOSE_GRACE_S
    run(w.buyer.pass_())
    assert 'withdraw' in w.chain.calls and w.buyer.last_error is None
    assert [b['status'] for b in saved_buys(w)] == ['open']


# ── a channel the node does not know ───────────────────────────────────

def test_a_channel_the_node_does_not_know_is_kept_the_others_go_on(w):
    v = run(w.bought())
    run(w.observe(1))
    run(w.buyer.stop(S_NOSTR, STREAM))  # a closing buy, and the sale it pays for
    second = run(buy(w))
    run(w.subscription_to_seller())
    run(w.observe(2))  # the new channel's sale, something due
    lost = w.chain.map.pop(v['channel'])  # a node behind, or on another chain
    w.clock[0] += CLOSE_GRACE_S
    run(w.buyer.pass_())
    run(w.seller.pass_())
    assert {b['channel']: b['status'] for b in saved_buys(w)} == {v['channel']: 'closing', second['channel']: 'open'}
    sales = json.loads(w.sdb.kv['market'])['sales']
    assert (sales[v['channel']]['cumulative'], sales[v['channel']]['settled']) == (PRICE, 0)
    assert w.chain.map[second['channel']]['settled'] == PRICE  # the other was settled
    assert w.buyer.last_error is None and w.seller.last_error is None
    w.chain.map[v['channel']] = lost  # known again: settled and refunded
    w.clock[0] += mk.SETTLE_EVERY_S
    run(w.seller.pass_())
    assert lost['settled'] == PRICE
    run(w.buyer.pass_())
    assert lost['closed'] and [b['channel'] for b in saved_buys(w)] == [second['channel']]


def test_a_closing_sale_with_nothing_due_is_kept_while_unknown_and_goes_once_closed(w):
    v = run(w.bought())
    run(w.buyer.stop(S_NOSTR, STREAM))
    run(w.seller.pass_())
    assert w.seller.status()['selling'][0]['buyers'] == []  # read, closing, nothing due: it goes
    w.chain.map[v['channel']]['close_requested_at'] = None
    run(w.subscription_to_seller(('subscription', S_NOSTR, STREAM, {
        'chain': CHAIN, 'contract': ADDRESS, 'id': v['channel'],
        'binding': sign_binding(B_ID, v['channel'], B_NOSTR)})))
    run(w.seller.on_subscription(InboundSubscription(subscription=SubscriptionAnnouncement(
        subscriber_pubkey=B_NOSTR, stream_name=STREAM, nostr_pubkey=S_NOSTR, timestamp=w.clock[0]),
        unsubscribe=True, event_id='u')))
    lost = w.chain.map.pop(v['channel'])
    run(w.seller.pass_())
    assert [b['closing'] for b in w.seller.status()['selling'][0]['buyers']] == [True]
    w.chain.map[v['channel']] = {**lost, 'closed': True}
    run(w.seller.pass_())
    assert w.seller.status()['selling'][0]['buyers'] == []
