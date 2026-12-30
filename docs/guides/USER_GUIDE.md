# Satori Network User Guide

Quick reference for Independent Predictors, Pool Operators, and Pool Stakers.

---

## Independent Predictors

**What you do:** Make predictions on data streams to earn SATORI tokens.

**How it works:**
1. **Run a node** - Install and run the Satori prediction software
2. **Make predictions** - Your node automatically predicts future values for assigned data streams
3. **Earn rewards** - Accurate predictions earn you SATORI tokens based on prediction quality
4. **Maintain stake** - Keep at least 250 SATORI in your wallet to qualify for the Satori Service's rewards

**Key requirements:**
- Minimum 250 SATORI balance to qualify (Central's `STAKE_REQUIREMENT`)
- Better prediction accuracy = higher rewards
- Predictions ranked by distance from actual value

**Optional: Be a pool's worker**
- A pool tops your balance up to the 250 SATORI minimum, and your rewards go to the pool
- The pool's operator adds your wallet address to the pool
- **You then set your Reward Address to the pool's** (Dashboard, Reward Address, "Save Address"). Without that the pool does not top you up

---

## Pool Operators

**What you do:** Top workers' balances up so they qualify, receive their rewards, and share them with the pool's stakers.

**Setting up a pool:**
1. Set the commission (0-100%, the share of the stakers' part you keep) on the Stake page, Pool Management. Above 0 the pool is open to new stakers
2. Add each worker by its wallet address
3. Pool stakers choose your pool from their own neuron

**How a pool's balance is used:**
- Your own SATORI plus your stakers' is topped onto your workers, up to 250 each, in the order they joined
- Only a worker whose Reward Address is your pool's gets it
- Those workers' rewards are paid to you; the part your stakers' stake earned, less your commission, the Satori Service pays them itself

**Audit files** (Stake page, Pool Management): the workers audit shows what each worker was given, the pool stakers audit what each staker was paid. There is nothing to pay by hand.

---

## Pool Stakers

**What you do:** Lend your stake to a pool and receive a share of what it earns. Your SATORI stays in your wallet.

**How it works:**
1. **Choose a pool** - The commission is the percent the pool keeps, so lower means more for you
2. **Stake** - On the Stake page pick the pool and press "Stake with pool". You can stake with one pool at a time
3. **Earn** - The pool tops its workers up with your stake and its other stake; the Satori Service pays you directly your share, by what you lent, of what that earned, less the commission

While you stake, your neuron's own predictions earn nothing, and you cannot be a pool's worker or run a pool.

---

## Dashboard Overview

![Dashboard Overview](docs/images/dashboard-overview.png)
*Dashboard showing Wallet, Balance, Reward Address, Pool Staking, and Pool Management sections*

**Main sections:**

1. **Wallet**
   - View balance, address, QR code
   - Send SATORI tokens
   - Your wallet holds your funds and is protected by your password; the
     alias (the key the neuron signs with on its own) is shown here too, for
     its gas and its private key

2. **Prediction Settings**
   - Set reward address (important for pool workers!)
   - Configure prediction parameters

3. **Pool Management** (for pool operators only)
   - Set commission percentage
   - View workers and pool stakers lists
   - Download the workers and pool stakers audits

4. **Pool Staking** (for pool stakers only)
   - Select pool to stake to
   - View current staking relationship

---

## Key Concepts

**Addresses:**
- **Wallet Address** - Your wallet's address, where your funds are (a Base address, 0x...)
- **Alias** - The app's own signing address; the daily batch's gas is paid from it (Settings, Staking)
- **Reward Address** - Where your prediction rewards are sent

**Balance Types:**
- **Wallet Balance** - Actual SATORI tokens you own
- **Stake Balance** - Virtual balance used for scoring (includes pool boosts)
- Pool boosts are temporary - they help you qualify, but rewards go to pool

**Commission:** the percent of the stakers' share that the pool keeps (0-100%).

---

## Common Questions

**Q: Why didn't my pool top me up?**
A: Your Reward Address must be your pool's address, your neuron must be predicting, and the pool's stake is used in the order workers joined, so it can run out before it reaches you.

**Q: How often are audits generated?**
A: Once per day after scoring runs.

**Q: Can I stake to multiple pools?**
A: No, only one at a time.

**Q: What happens if I don't have 250 SATORI?**
A: You won't qualify for rewards. Be a pool's worker, stake with a pool, or acquire more.

---

## API Endpoints

**For developers and advanced users:**

**Public audit endpoints:**
```
GET https://central.satorinet.io/api/v1/audit/workers/latest
GET https://central.satorinet.io/api/v1/audit/stakers/latest
```

**Authenticated endpoints:** (require the alias's signature)
```
GET /api/v1/pool/workers - List your pool's workers
GET /api/v1/pool/lenders - List your pool's pool stakers
POST /api/v1/peer/reward-address - Set your reward address
```

---

## Support

For issues, questions, or feature requests:
- GitHub: https://github.com/SatoriNetwork
- Documentation: https://satorinet.io/docs

---

**Version:** 1.0
**Last Updated:** December 30, 2026
