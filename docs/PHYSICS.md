# Physics models

What TwinLight computes, which published formulation each part follows, and —
just as importantly — where the implementation simplifies its source. Read the
[limitations](#known-limitations) section before quoting numbers from the twin
in a paper.

Reference numbers in brackets point at the
[References](../README.md#references) section of the main README. Citation keys
in `[monospace]` are the keys used in source-code comments, so any equation here
can be traced to the line that implements it.

## Structure

```
             ┌──────────────────────────────────────────┐
  topology → │  QoT baseline (once per lightpath)       │ → OpmBaseline
             │  GNPy split-step  or  closed-form GN/EGN │
             └──────────────────────────────────────────┘
                                 │  cached
                                 ▼
             ┌──────────────────────────────────────────┐
   time t →  │  Transient layer (every read)            │ → measurements
             │  EDFA · polarization · EEPN · thermal    │
             └──────────────────────────────────────────┘
```

The split matters: the baseline is expensive and stable, so it is computed once
per service and cached; the transient layer is cheap and is deliberately *not*
cached, so every OPM read reflects the instant it was made.

## 1. QoT baseline

Both backends produce the same backend-agnostic `OpmBaseline` — GSNR, OSNR,
accumulated chromatic dispersion, mean PMD, latency — so downstream code and
results stay comparable.

### GNPy backend (default)

Split-step propagation through the designed network using the `gnpy` library
[[10]](../README.md#ref-10). Practical details that matter:

- Amplifier placement and power design happen once at startup via
  `designed_network(equipment, network)`.
- **The reported channel is the service's own**, at its assigned central
  frequency, launch power and media-channel width, on a fully loaded line —
  not the worst channel of a comb. The rest of the line is the equipment
  library's **SI comb** (`physics/channel_plan.py:line_comb`; with GNPy's
  bundled library, 76 channels on the 50 GHz grid, 191.35–195.10 THz, at SI
  `power_dbm`): the SI channels whose slot overlaps the service's media
  channel are removed, the service channel is inserted, and — as GNPy's
  `filter_si` does for a request — channels outside the band common to the
  path's amplifiers are left out, since the first EDFA would drop them.
  Metrics are read at the service channel's frequency after propagation.
- The same channel is evaluated everywhere: at admission, for the cached
  baseline, in the QoT what-if, and for the `/internal/path-info` estimate
  (the block admission would assign that format on that route).
- Transceivers are called with a role: the first element of the path emits,
  the last receives.
- Path elements are deep-copied before propagation, because propagation mutates
  element state and the cached network must not drift.
- `si.pmd` and `si.latency` are per-channel arrays, not scalars.

### Launch power

A channel's launch power is a property of the line, not of the modulation
format, so it comes from the equipment library: SI `power_dbm`, the
per-channel power the amplifiers are designed for (GNPy's bundled
`eqpt_config.json` when no library is configured — 0 dBm). A service may ask
for its own through `otsi-config/channel-output-power`, which
`tapi-photonic-media.yang` gives in **0.01 dBm** (a decimal64 with no `units`
statement; the description reads "The output power for this interface in .01
dBm"), so `150` is 1.5 dBm. The power in effect is what the end-point reports
and what propagation uses.

- **GNPy.** The comb's transmitters emit SI `tx_power_dbm`. The service
  channel's transmitter emits P and the channel carries an offset
  `delta_pdb = P − SI power_dbm`. GNPy's ROADMs set every channel to their
  per-channel target plus its `delta_pdb` (`gnpy.core.elements.Roadm`), so a
  transmitter power alone would be erased at the first ROADM; the offset
  survives, and the channel runs that many dB above or below its neighbours
  along the line, whose absolute level stays the one the design chose.
- **EGN.** The same offset: the channel runs `P − SI power_dbm` above the
  reference channel at every amplifier and fiber input. The reference levels
  are the design's (booster and inline amplifiers at SI `power_dbm` plus
  their `delta_p`), so both backends put the channel at the same power
  everywhere.

### EGN backend

A closed-form Gaussian-Noise model implemented directly in
[`physics/egn_kernel.py`](../src/twinlight/physics/egn_kernel.py), with no
dependency beyond NumPy. Each noise source is compared with the channel's
power where the source adds it, and the inverse SNRs add along the path
(incoherent accumulation, Carena *et al.* 2012 `[Carena_2012]`
[[8]](../README.md#ref-8); the lightpath-GSNR abstraction of Curri 2022
`[Curri_2022]` [[10]](../README.md#ref-10)):

```
1/GSNR = Σ_amplifiers NF·h·ν·B / P_in  +  Σ_fibers P_NLI / P_in
```

- **ASE** is GNPy's amplifier convention (`Edfa.noise_profile`): `NF·h·ν·B`
  referred to the amplifier input, at the channel's own frequency.
- **NLI** is the incoherent GN model, Poggiolini *et al.* 2014
  `[Poggiolini_2014]` [[33]](../README.md#ref-33), Eq. 120 with ψ from
  Eq. 123 of the arXiv version, for the channel on itself (weight 16/27,
  Δf = 0) and for every co-propagating channel (weight 32/27). It is the
  expression GNPy's `gn_model_analytic` evaluates, written here with the
  kernel's field attenuation (α_power = 2α); both terms are checked against
  `gnpy.core.science_utils.NliSolver._psi` to 1e-9 in the tests. Each
  fiber's own γ and |β₂| come from the equipment library (GNPy's SSMF:
  γ = 1.265 W⁻¹km⁻¹, |β₂| = 21.3 ps²/km, also the defaults without one).
- **Modulation-format correction** of the cross-channel term
  (`physics.nli_model: egn`, the default; `gn` turns it off). The GN model
  treats every signal as Gaussian noise. A QAM signal is not, and the EGN
  model of Carena *et al.* 2014 `[Carena_2014]` [[9]](../README.md#ref-9)
  shows that the GN model then overestimates the NLI one channel causes on
  another, most at short reach and for low-order formats. The kernel adds,
  per pump k, the closed-form correction of Semrau *et al.* 2019
  `[Semrau_2019]` [[35]](../README.md#ref-35), Eq. 15 without inter-channel
  stimulated Raman scattering (C_r = 0, ᾱ = α) or dispersion slope, with the
  φ_i,k of the paper's erratum (the printed version has a misprint; the
  arXiv text does not):

  ```
  η_corr ≈ η_1 + ñ·η_a          (Eq. 8; ñ = 0 for one span, ñ = n for n spans)
  η_1 = (80/81) Φ_k (P_k/P_i)² γ²/B_k · atan(φ_ik B_i/α)/(φ_ik α) · (α L_eff)²,
        φ_ik = 2π² |Δf| |β₂|                                      (Eq. 9 with Eq. 14)
  η_a = (80/81) Φ_k (P_k/P_i)² γ²/B_k · L_eff² · 2π/(|φ| B_k²)
        · [(2|Δf| − B_k) ln((2|Δf| − B_k)/(2|Δf| + B_k)) + 2 B_k],
        φ = 4π² |β₂| L                                            (Eq. 12)
  P_NLI,corr = η_corr · P_i³ at the fiber input
  ```

  with α the *power* attenuation (twice the kernel's field α) and
  Φ_k = E|X|⁴/E²|X|² − 2 the pump's excess kurtosis: −1 for QPSK, −17/25 for
  16QAM, −13/21 for 64QAM, 0 for a Gaussian signal (Semrau Table I;
  Poggiolini *et al.* 2015 list 1, 17/25, 13/21 with the opposite sign). Φ is
  computed from the constellation's moments in `physics/modulation.py` and
  listed under `/transparent` `ModulationList`. η_1 is the correction in a
  span the pump enters un-dispersed; η_a is the slope per span for many
  spans, exact in closed form (Semrau's Appendix). For |Δf| ≫ B_k, η_a is
  Poggiolini *et al.* 2015 `[Poggiolini_2015]` [[36]](../README.md#ref-36)
  Eq. 2 for one interferer, the per-span term the optical-networking-gym
  kernel applies.

  Semrau's links are uniform and every channel is launched at the first
  span; the twin's lightpaths share only part of a route over spans that
  differ. The correction is therefore applied per pump and per
  **co-propagation run** (a stretch of consecutive fibers both routes
  traverse), each fiber with its own γ, |β₂|, loss and length and both
  powers at its input, as the GN terms are:

  - η_1 once, on the run's first fiber, and only if the pump enters that
    fiber straight from its transmitter (the first fiber of its own route).
    A pump that joins after travelling elsewhere is already dispersed and
    gets none.
  - η_a on every fiber of the run, except a one-fiber run with an
    un-dispersed pump, which is Semrau's n = 1 (ñ = 0).
  - η_1 is scaled by (α L_eff)². Eq. 14 is the lossy-span link function
    (1/α² at the CUT's centre rather than L_eff²), and the GN term above is
    the lossy-span shape scaled by L_eff², so the scaled form keeps the
    correction's ratio to the GN term independent of the span length.
  - A bound: over a run, a pump's corrected contribution is never below
    (1 + (5/6)Φ_k) times its GN contribution. 5/6 = (80/81)/(32/27) is the
    factor of Φ in Semrau Eq. 16, so the bound is the correction of a pump
    entering a single span un-dispersed; with Φ ≥ −1 (any constellation) the
    corrected NLI stays positive. η_a exceeds the bound on spans below about
    8 dB of loss, where its per-span ratio to the GN term, (5/6)|Φ|·2/(αL) for
    |Δf| ≫ B_k, passes 5/6, and Eq. 8 does on runs of two or three short
    spans, where ñ = n overshoots: the bound guards the formula outside its
    range ([Known limitations](#known-limitations)).
  - The self-channel term is not corrected; neither closed form corrects it.

  `physics.nli_model: gn` gives the plain GN model, bit for bit what the
  backend computed before the correction existed and the expression GNPy's
  `gn_model_analytic` evaluates. The GNPy backend ignores the setting: GNPy
  has no modulation-format correction.

The kernel's structure derives from the Cython QoT kernel in
[optical-networking-gym][ong] [[18]](../README.md#ref-18), a project by the same
author.

**Power budget per link.** Each terminal-to-terminal link is walked once for
a reference channel at SI `power_dbm`: the booster after the source ROADM,
then each fiber with its connector losses (`con_in`, `con_out`) and input
padding (`att_in`), then the amplifier after it. An amplifier in power mode
holds its output at the reference plus its `delta_p`; one in gain mode
applies `gain_target`; the booster's gain is its designed `gain_target`
(the ROADM's output to the booster's target). An amplifier's noise figure is
GNPy's own model for its type at that operating gain (`Edfa._calc_nf`), so a
fiber whose loss rises raises the next amplifier's gain and moves its NF the
way GNPy's would. A channel launched at P sits `P − SI power_dbm` above the
reference everywhere (see [Launch power](#launch-power)).

**Amplifiers over frequency.** That NF is the band average (GNPy's
`nf_avg`). An equipment model may also vary over frequency, and GNPy then
gives every channel its own NF and gain when it propagates
(`Edfa.interpol_params`):

- NF(f) = nf_avg + nf_ripple(f) (`Edfa._calc_nf`);
- G(f) = gain_ripple(f) + gain_flatmax − voa + dgt(f)·x (`Edfa._gain_profile`,
  after di Muro 2000 `[diMuro_2000]` [[37]](../README.md#ref-37)), where voa and x set
  the average gain over the carriers, at their input powers, to the operating
  gain and give the amplifier's `tilt_target` through its dynamic gain tilt
  `dgt`.

nf_ripple, gain_ripple and dgt are the library's tables, linear in frequency
between the points of GNPy's grid. In GNPy's bundled library only the
`advanced_model` types have ripples. `high_detail_model_example` has 0.76 dB
of NF ripple and 0.33 dB of gain ripple peak to peak, and `Juniper_BoosterHG`
has 0.53 dB of gain ripple. Every type has a `dgt`, which matters only with a
nonzero `tilt_target`. A design that uses only flat types with no tilt target
(the default for both example networks) has no frequency dependence, and the
backend then computes exactly what it computed before it modelled any.

Where a link has such an amplifier, its plan also carries the SI comb along
the link as GNPy propagates it. The comb leaves the ROADM flat at the
reference power. Each amplifier runs GNPy's `interpol_params` on the comb at
the per-channel powers that reach it, which normalises its gain profile over
them. The fibers' losses, connectors and padding are flat and keep the
differences. Since GNPy's model is affine in the interpolated gain ripple and
dgt, the comb's gains fix voa and x exactly. The plan then records two
functions of frequency, exact at any frequency in the band (off the comb
too): each amplifier's NF ripple, and a channel's power offset from the
reference channel at the input of every amplifier and fiber of the link. At
each amplifier, a channel at f gets ASE from NF(f) against its own input
power there. In each fiber, its NLI uses its own offset power, and every
neighbour enters the fiber at the offset of its own frequency, in the GN term
and in the format correction. The far ROADM equalises every channel, so the
offsets restart at zero on each link, booster included. A write to the link
drops the plan and its profile.

**Line load: the lit lightpaths.** A channel's neighbours are the admitted
lightpaths, not an assumed comb. Each one adds cross-channel NLI in exactly
the fibers both routes traverse, at its own frequency, symbol rate and power
(and, with the correction, for its own modulation format), and nowhere else; a lightpath whose route is cut is a neighbour only on the
fibers before the cut. Lighting a lightpath therefore lowers the GSNR of every
lightpath it shares a fiber with, and removing it restores them; the twin
re-evaluates those lightpaths on each admission, removal and replacement,
before the request returns, so their operational-state never lags the change.
Under the GNPy backend every channel is evaluated on the fully loaded SI comb (GNPy
propagates one path at a time and cannot place a channel that joins or leaves
mid-route), so another lightpath does not change its result.

**Agreement with GNPy.** Given the same load and the plain GN model
(`physics.nli_model: gn`), the two backends agree:
within 0.05 dB on the test mesh, and within 0.25 dB over CORONET routes up to
2,850 km. Two residuals remain, both present before amplifier profiles and
the same with them. The OSNR is higher under EGN by an offset that is
constant over the band and grows with the route (0.009 dB on the mesh's
160 km, 0.045 dB at 669 km, 0.15 dB at 2,850 km). GNPy's ROADMs equalise a
channel's total power, signal plus the ASE and NLI it has gathered, so its
signal leaves each ROADM below the target by the noise fraction (0.36 dB at
the end of the 2,850 km route), while the EGN backend keeps the signal at the
target. Weighting each link's ASE in the EGN backend by GNPy's signal deficit
at the link's start accounts for 0.153 dB of the 0.161 dB offset at
2,850 km. The GSNR's residual also varies over the band (up to 0.1 dB at
669 km), because GNPy evaluates the dispersion slope and γ(f) per channel and
EGN takes them at one frequency. With the detailed amplifier
(`high_detail_model_example`) designed in place of `std_medium_gain`, a
channel's OSNR follows GNPy's at every frequency of the band to within those
offsets (peak to peak of the deviation over the band: 0.005 dB at 669 km, from
0.39 dB with the band-average NF and flat gain):

| Route (GN model, SI comb lit) | OSNR − GNPy, band average NF and flat gain | OSNR − GNPy, per channel | GSNR − GNPy, per channel |
|-------------------------------|-------------------------------------------:|-------------------------:|-------------------------:|
| Mesh A→B, 80 km | −0.044 … +0.262 dB (RMS 0.078) | +0.000 … +0.001 dB | −0.019 … +0.025 dB |
| Mesh A→C, 160 km | −0.036 … +0.270 dB (RMS 0.082) | +0.009 dB | −0.011 … +0.034 dB |
| CORONET Albany→Long Island, 669 km | −0.048 … +0.347 dB (RMS 0.129) | +0.044 … +0.049 dB | +0.010 … +0.096 dB |
| CORONET Abilene→Baltimore, 2,847 km | +0.004 … +0.299 dB (RMS 0.209) | +0.149 … +0.166 dB | +0.115 … +0.225 dB |

(76 channels, 191.35–195.10 THz; the same with the bundled library's flat
types: +0.042 … +0.048 dB and +0.141 … +0.162 dB of OSNR on the two CORONET
routes). With the modulation-format correction (the default) the EGN
backend's GSNR is higher by the correction. Measured for a channel at
193.1 THz, every channel at 0 dBm and 32 GBd, the GSNR gain over the GN model
when the neighbours are QPSK / 16QAM / 64QAM:

| Route | Fibers | GN model, full load (GNPy) | Full load: SI comb | Light load: 2 neighbours at ±50 GHz |
|-------|-------:|---------------------------:|-------------------:|------------------------------------:|
| Mesh A→B, 80 km | 1 | 24.49 dB (24.50) | +0.31 / +0.21 / +0.19 dB | +0.10 / +0.07 / +0.06 dB |
| Mesh A→C, 160 km | 2 | 21.48 dB (21.48) | +0.31 / +0.21 / +0.19 dB | +0.10 / +0.07 / +0.06 dB |
| CORONET Albany→Long Island, 669 km | 7 | 15.91 dB (15.87) | +0.32 / +0.22 / +0.20 dB | +0.10 / +0.07 / +0.06 dB |
| CORONET Abilene→Baltimore, 2,847 km | 32 | 11.09 dB (10.94) | +0.34 / +0.23 / +0.21 dB | +0.11 / +0.07 / +0.07 dB |

The GSNR gain is similar at 80 and 2,847 km because two effects cancel. On
the one-span link the correction removes 60 % of the NLI of a QPSK comb, but
NLI is 12 % of the noise there; at 2,847 km NLI is 25 % of the noise and the
correction removes 30 % of it, since the single-span term counts once and the
per-span slope is smaller.

**Shared amplifier placement.** The GN model needs every fiber to end in an
amplifier: a single un-split 336 km span would be modelled as one amplifier
making up ~67 dB, and GSNR would land far below anything physical.

To avoid that, when an equipment library is configured the EGN backend runs the
topology through GNPy's `designed_network()` — the same amplifier placement the
GNPy backend uses — and consumes the result. `designed_network()` splits long
fibers into ~90 km sub-spans, inserts boosters and preamplifiers, and sets
every amplifier's operating point, and the designed network is serialised
back to GNPy JSON (via `network_to_json`) so the EGN converter reads it
unchanged. Both backends therefore propagate over *identical* fibers and
amplifiers at identical operating points; they differ only in how the noise
is computed.

The GNPy-format topology remains the single source of truth: `TapiContext`
parses it for the T-API model and for routing, and the designed, amplified view
is derived from it. The EGN backend exposes that view as its
`element_topology`, so the twin lists the same elements under both backends:
the link index behind `/LinkList` and parameter paths, the T-API physical
inventory, and the fibers a cut can name. A cut of a fiber the design split
removes the parsed fiber it came from from the routing graph, and the link
stays cut while any of its sub-spans is.

Without an equipment library the design step is skipped and the topology is used
as written, which stays correct for topologies that already specify their own
amplifiers and keeps the backend usable with no equipment file at all. The
amplifiers then use the noise figure their JSON gives (`nf0`, else the mean of
`nf_min`/`nf_max`, else 6 dB); a fiber with no amplifier after it is charged
an implicit one with that default, restoring the level its span lost; and the
first fiber of a link without a booster is launched at the reference power.

## 2. Transient layer

Four models are composed in
[`physics/transients/cascade.py`](../src/twinlight/physics/transients/cascade.py).
Each contributes an additive delta in dB (or ps) on top of the baseline.

### Two tracks, on purpose

The combiner keeps **separate GSNR and OSNR tracks**:

| Model | → GSNR | → OSNR | Why |
|-------|:------:|:------:|-----|
| EDFA reservoir | ✔ | ✔ | Gain excursions change signal and ASE power alike |
| PDL (polarization) | ✔ | ✔ | A polarization-dependent loss imbalance is an optical-domain effect |
| Environmental loss | ✔ | ✔ | Span loss changes the amplifier's noise contribution |
| Phase noise (EEPN) | ✔ | ✘ | EEPN is a **DSP-domain** impairment: it degrades the recovered constellation without changing the optical noise power an OSNR meter would read |

Getting this routing wrong is a common way for a twin to produce impossible
telemetry (OSNR degrading with no optical cause). It is explicit here so it can
be checked.

### Which reference bandwidth an SNR is quoted against

An SNR means nothing without the bandwidth its noise was measured over, and
this project reports two references. They are not interchangeable and the
difference is not small — 4.08 dB at 32 GBd.

| Field | Reference | Use |
|-------|-----------|-----|
| `gsnr-db` | Signal bandwidth (the baud rate) | What the receiver sees. **This is the one admission compares against `req_gsnr_db`**, and the two must stay on the same reference or the thresholds mean nothing |
| `osnr-db` | Signal bandwidth | The ASE-only counterpart of `gsnr-db`, on the same footing |
| `osnr-01nm-db` | 0.1 nm (12.5 GHz at 1550 nm) | What the literature and an OSA quote. Derived, for comparison with published figures |

The conversion is `10·log10(baud_rate / 12.5 GHz)` — a constant in dB, so it
commutes with the transient layer's additive perturbations and can be applied
once at the end (`modulation.py:osnr_to_01nm_db`). gnpy draws the same
distinction between its `osnr_ase` and `osnr_ase_01nm`.

> **If you quote an OSNR from this twin, say which one.** A reader who sees
> "OSNR 13.4 dB" will almost certainly assume 0.1 nm and conclude the link is
> 4 dB worse than the model actually says. `gsnr-db` is deliberately *not*
> offered at 0.1 nm: a 0.1 nm GSNR compared against the required-GSNR table
> would admit lightpaths that cannot carry traffic.

### Deterministic pseudo-randomness

Every model that needs a per-element random-looking value derives it from an MD5
hash of `(element_uid, metric_name)` — `cascade.py:hash_phase()`. Two
consequences:

- The twin is **reproducible**: the same topology gives the same trajectories on
  every run and every machine, which is what makes a recorded experiment
  re-runnable.
- Values are **decorrelated across elements**, so a cascade does not degenerate
  into every amplifier drifting in lockstep.

### 2.1 EDFA gain reservoir

`physics/transients/edfa_reservoir.py` — the only **stateful** model.

The Giles–Desurvire / Sun–Zyskind reservoir model [[2]](../README.md#ref-2)
describes EDFA gain during channel add/drop. The governing ODE (Bononi & Rusch
1998 Eq. 5 `[Bononi-Rusch]` [[1]](../README.md#ref-1)):

```
dr/dt = −r(t)/τ + Σ Qⱼⁱⁿ(t) · [1 − exp(Bⱼ·r(t) − Aⱼ)]
```

has the exponential step response of their Eq. 19:

```
r(t) = r_ss_new + (r_ss_old − r_ss_new) · exp(−(t − t_event) / τ_e)
```

where τ_e (Eq. 29) is input-power dependent and **asymmetric**: ≈1–10 µs for a
channel add, ≈100–500 µs for a drop.

**Magnitude.** A saturated amplifier holds its total output power, so the
swing in surviving-channel power follows "the ratio of the number of channels
initially to the number of surviving channels" (Sun *et al.* 1997, § Single
EDFA, [[2]](../README.md#ref-2)):

```
Δ = 10·log10(N_before / N_after)
```

negative for an add, positive for a drop: −0.05 dB for one channel onto 87,
−3 dB for one onto one. With no channel before or after there is no surviving
channel and no swing.

**Cascade.** Along a chain carrying the same channels the first amplifier sets
a channel's share of the output power and the others conserve it; Sun *et
al.*'s cascade simulation shows the overshoot approaching "but never
exceed[ing]" a bounded value. The amplifiers of one ROADM-to-ROADM link carry
the same lightpaths, so a route counts each run of consecutive amplifiers with
the same event record (one link, one load step) once, and adds the runs: a
further swing appears only where the channel meets amplifiers whose load
changed differently. The transient's **rate** scales linearly with the number
of EDFAs (Sun *et al.*, *Electron. Lett.* 1997,
[[34]](../README.md#ref-34)), so an event that touched M of the route's
amplifiers relaxes with τ_e / M. Without AGC, cascades in packet-like
operation reach ~28 dB p-p [[3]](../README.md#ref-3); the AGC assumption
below is what keeps this model's excursions transient.

**Reference load.** The channel counts are the lit lightpaths through each
amplifier, under both backends. The GNPy backend's QoT baseline assumes the
full SI comb on every line, but the reservoir does not: an excursion is what an
amplifier carrying only the lit lightpaths would see, not one whose empty
slots are filled with loading channels.

**The steady state is zero deviation**, and this is the load-bearing detail.
Between events an AGC-controlled, gain-flattened EDFA delivers its designed
per-channel gain whatever its loading — and that designed operating point is
precisely what the QoT baseline already represents, since `designed_network()`
sets every amplifier's operating point before propagation. So `r_ss_old` and
`r_ss_new` both map to *zero* deviation from the baseline, and what this model
contributes is the excursion between them, summed over the route's runs r:

```
Δ(t) = Σ_r Δ_r · exp(−(t − t_r) · M_r / τ_e),   Δ_r = 10·log10(N_before / N_after)
```

The peak is the saturated amplifier's swing, the upper bound for an AGC loop
slower than the reservoir; the loop's own response is not modelled. Treating
the steady state itself as a load-dependent penalty would double-count loading
the baseline has already priced in. Before this revision every amplifier added
its own fixed 0.3 dB per channel: one channel onto a 40-amplifier route swung
the GSNR by −12 dB, where the ratio gives −0.05 dB on a loaded line.

`EdfaStateTracker` is owned by `TapiContext` and updated whenever a service is
created or deleted — so an add/drop event on one lightpath perturbs every other
lightpath sharing those amplifiers, which is the whole point of modelling it.
Every reader of a lightpath (the OPM endpoints, the gNMI stream, Prometheus
and the eye and constellation diagrams) applies that one tracker; there is no
stateless form of the model.

### 2.2 Polarization: PMD drift and PDL

`physics/transients/polarization.py`. Two distinct effects.

**PMD.** The DGDs of concatenated fibers add in quadrature, per the
Gordon–Kogelnik framework `[Gordon-Kogelnik]` [[4]](../README.md#ref-4). Fiber
i carries τᵢ ∝ √Lᵢ (the PMD coefficient is in ps/√km), normalised so that
√(Σ τᵢ²) is the baseline PMD, and each τᵢ drifts sinusoidally (default ±10 %,
90 s period, phase from the fiber UID):

```
ΔPMD(t) = √(Σ (τᵢ · (1 + a·sin(2πt/T + φᵢ)))²) − √(Σ τᵢ²)
```

The drift is signed, has period T, and stays within ±a of the baseline; a
single fiber moves by exactly ±a. Before this revision the twin returned the
root-sum-square of the perturbations alone: never below the baseline, with
period T/2, and about 0.3 % peak to peak on a 32-fiber route.

**PDL.** A coherent link is treated as a cascade of N discrete *hinges* —
ROADMs/WSSs and EDFAs — following Zarkosvky & Shtaif 2020
`[Zarkosvky-Shtaif 2020]` [[5]](../README.md#ref-5). Each hinge j contributes a
power transfer (their Eq. 5):

```
aⱼ = (1 + γⱼ·cos θⱼ) / √(1 − γⱼ²)
```

where γⱼ is the hinge's PDL and θⱼ its alignment with the signal SOP. Three
implementation choices give this its behaviour:

1. Each hinge's PDL is drawn from a **Maxwell distribution** seeded by the
   element UID, with the mean taken from `pdl_per_roadm_db` /
   `pdl_per_edfa_db` and the rare upper tail truncated
   ([[15]](../README.md#ref-15), [[16]](../README.md#ref-16)).
2. Each hinge's alignment `cos θⱼ` drifts with an **incommensurate period**
   (base period detuned ±25 % by UID), so over time the joint alignment space is
   covered ergodically without an explicit Monte-Carlo loop.
3. The resulting OSNR penalty depends on where ASE enters relative to the
   hinges — the `ase_distribution` setting (`distributed` / `rx` / `tx`),
   following D'Amico OFC 2023 [[15]](../README.md#ref-15) and Miotto OFC 2025
   [[16]](../README.md#ref-16).

The hinge model is used rather than the closed-form PDL penalty from the IM/DD
literature, which is not valid for coherent systems.

### 2.3 Phase noise (EEPN)

`physics/transients/phase_noise.py`.

For long-haul coherent links the dominant residual phase impairment is
**equalization-enhanced phase noise**: the interaction between local-oscillator
phase noise and accumulated chromatic dispersion, which grows with link length
(Shieh & Ho 2008, Eq. 33–41 `[Shieh-Ho]` [[11]](../README.md#ref-11)):

```
α         = π·c / (2·f₀²) · |D_t| · B · Δν_LO
penalty_dB = 10·log₁₀((GSNR_lin·α + 1) / (1 − α))
```

with D_t the accumulated dispersion [s/m], B the baud rate, Δν_LO the LO
linewidth, f₀ the carrier frequency, and GSNR_lin the **pre-EEPN** GSNR.

Three properties are worth noting because they distinguish EEPN from a naive
linewidth penalty:

- It is **dispersion-dependent** — 1000 km incurs roughly 100× the penalty of
  10 km.
- Only the **LO** linewidth matters; transmitter phase noise largely cancels
  through the fiber-plus-equalizer path. `tx_linewidth_hz` therefore does not
  drive this penalty.
- It **grows with GSNR**, so it bites hardest on the links that would otherwise
  be healthiest.

### 2.4 Environmental drift

`physics/transients/environmental.py`. Disabled by default (`enabled: false`),
because a 24-hour cycle is longer than most experiments.

Ambient temperature follows a diurnal sinusoid (`temp_variation_c`,
`temp_cycle_period_s`, shifted by `timezone_offset`), driving two effects:

- **Chromatic dispersion drift** via dD/dT = −0.0015 ps/(nm·km·°C): dispersion
  falls as the fiber warms. Kato *et al.* 2000 `[Kato]`
  [[13]](../README.md#ref-13) measure −0.0005 (dispersion-flattened fiber) to
  −0.0038 (large-core NZ-DSF) and find the coefficient follows the dispersion
  slope; they give no G.652 value (see [Known limitations](#known-limitations)).
- **Fiber loss variation** via dα/dT ≈ 2×10⁻⁴ dB/(km·°C)
  **[CITATION NEEDED]**: no published measurement on deployed G.652 fiber is
  recorded for this value. A 5 °C swing changes a 100 km span's loss by
  δ ≈ 0.1 dB.

  The amplifiers hold their output power: GNPy's `designed_network()` designs
  them in power mode (`Span.power_mode` in the equipment library), and the EGN
  backend uses the same design. Each amplifier makes up its span's extra
  loss, so the launch powers and the NLI do not move, while each one's ASE
  relative to the signal rises by its span's δ. With the noise terms adding
  incoherently (Carena *et al.* 2012 `[Carena_2012]`
  [[8]](../README.md#ref-8)):

  ```
  1/OSNR' = 10^(δ/10) / OSNR
  1/GSNR' = 1/GSNR + (10^(δ/10) − 1) / OSNR
  ```

  The OSNR falls by δ, the change of **one** span, whatever the route's span
  count, and the GSNR by less: by the share of ASE in its noise. δ is taken
  at the route's mean span length. Before this revision the GSNR fell by the
  summed loss change of every span, ±2.85 dB for a 5 °C swing on a 2847 km
  route, where output-power control gives ±0.1 dB.

## 3. From GSNR to BER, Q, post-FEC BER and GMI

`physics/ber_conversion.py`, `physics/fec.py`, `physics/gmi.py`. After the
transient layer perturbs GSNR, everything in this section is recomputed from
it — never carried over from the baseline.

### Pre-FEC BER and Q

The Gaussian approximation for Gray-coded square M-QAM on the AWGN channel,

    BER ≈ (2 / log2 M) · (1 − 1/√M) · erfc( √( 3·SNR / (2(M − 1)) ) )

with SNR = GSNR, evaluated through `scipy.special.erfc` and inverted to
Q = √2·erfcinv(2·BER) with `erfcinv` [[14]](../README.md#ref-14). For QPSK
the expression is exact, BER = ½·erfc(√(SNR/2)), so Q² = SNR. This assumes
ideal DSP with no implementation penalty beyond the GSNR already computed.

### Post-FEC BER: two models, two KPIs

No closed form gives the post-FEC BER of an arbitrary code, so two models
with different validity are reported side by side. Both take the pre-FEC BER
above as input and are configured in the `fec` section
([CONFIGURATION.md](CONFIGURATION.md#fec--post-fec-ber-models)).

**`post-fec-ber-threshold` — threshold model.** The network-planning
convention: at or below the code's pre-FEC BER limit, the code delivers its
specified output BER (`post_fec_ber_floor`, 1e-15 by default, or the input if
that is already lower); above it, the decoder fails and the input BER passes
through. It applies to any code, hard- or soft-decision, given its limit, but
it is a step: it locates the cliff, not the shape of the waterfall.

**`post-fec-ber-hd` — bounded-distance hard-decision decoding.** For a
t-error-correcting block code of n symbols over GF(2^m) with independent bit
errors at rate p, the decoded symbol error rate is Sklar's
[[29]](../README.md#ref-29) (Ch. 8)

    P_E = (1/n) · Σ_{j=t+1..n} j · C(n,j) · p_s^j · (1 − p_s)^(n−j),   p_s = 1 − (1 − p)^m

evaluated as the binomial tail P_E = p_s · P[Binomial(n−1, p_s) ≥ t], which
`scipy.stats.binom.sf` computes accurately where the sum underflows. Sklar
converts symbols to bits as though every wrong output symbol were random,
P_B = 2^(m−1)/(2^m − 1) · P_E. TwinLight instead keeps the channel's bit
errors in the wrong symbols — a failed bounded-distance decoder passes the
received word through — so P_B = P_E · p/p_s. This reproduces the published
6.2 dB net coding gain of RS(255,239) at 1e-15 [[30]](../README.md#ref-30),
where Sklar's factor gives 6.1 dB, and it tends to p, rather than to roughly
m·p/2, once decoding always fails. The default code is the ITU-T G.709 GFEC,
RS(255,239) [[32]](../README.md#ref-32).

### GMI and NGMI

**`gmi-bits-per-symbol`, `ngmi`.** The generalized mutual information is the
achievable rate of a bit-wise soft-decision receiver (BICM), and the quantity
a soft-decision FEC threshold is properly stated in: Alvarado *et al.*
[[31]](../README.md#ref-31) show that, unlike pre-FEC BER, it predicts
post-FEC BER consistently across modulation formats and code rates.

    GMI = Σ_k I(B_k; Y) = m − Σ_k E[ log2( Σ_{x'} p(y|x') / Σ_{x' : b_k(x') = b_k(x)} p(y|x') ) ]

for uniform symbols on the AWGN channel at SNR = GSNR. Both polarizations see
that SNR, so the GMI is per polarization, in bit per 2D symbol, and
NGMI = GMI / m lies in [0, 1]. A Gray-labelled square M-QAM is the product of
two Gray-labelled √M-PAMs and each bit depends on one quadrature, so the GMI
is twice the PAM's and the expectation is a 1D integral. It is evaluated with
64-node Gauss–Hermite quadrature — deterministic, below 1e-5 bit of
quadrature error, and under 0.1 ms for 64QAM — and the tests check it against
a seeded Monte-Carlo estimate on the full 2D constellation.

The GMI is not turned into a post-FEC BER: that needs a per-code NGMI
threshold or waterfall, which is not modelled. With uniform Gray-labelled QAM,
Gaussian noise and overheads up to about 25 %, an NGMI threshold and a pre-FEC
BER threshold are near-equivalent — at a pre-FEC BER of 2e-2 the NGMI is
0.923, 0.924 and 0.925 for QPSK, 16QAM and 64QAM — so the GMI's advantage
shows where those assumptions break: low code rates, probabilistic shaping,
non-Gaussian noise.

### Modulation formats

| Format | Bits/symbol | Required GSNR | Baud rate |
|--------|-------------|---------------|-----------|
| DP-QPSK | 2 | 8.5 dB | 32 Gbaud |
| DP-16QAM | 4 | 14.5 dB | 32 Gbaud |
| DP-64QAM | 6 | 20.5 dB | 32 Gbaud |

Required-GSNR values are the admission thresholds; `rmsa.qot_margin_db` is added
on top before a service is accepted. They do not sit at one common pre-FEC
BER: DP-QPSK's 8.5 dB is at the 7% HD-FEC limit of 3.8e-3, but DP-16QAM's and
DP-64QAM's give 6.6e-3 and 6.1e-3 — reaching 3.8e-3 takes 15.2 and 21.1 dB.
See the known limitations below.

**Admission gates on the pristine baseline, not on a transient-inclusive
sample**, and `rmsa.qot_margin_db` (1.5 dB by default) is the documented
allowance for the transient layer — the same role a system margin plays in
network design. This is deliberate: a sample is a point in time, so gating on
one would make admission depend on the phase of the PDL drift at the instant
the request arrived, and two identical requests seconds apart could decide
differently. The margin has to cover the transient layer's realistic excursion;
on the bundled CORONET scenario the layer contributes about −0.1 dB (EEPN) and
±0.3 dB (PDL), comfortably inside it. Widen the margin before enabling a model
whose excursions could exceed it.

## 4. Eye and constellation synthesis

`output/eye_diagram.py` and `output/constellation.py` synthesise diagrams
*statistically* from the current OPM rather than from a waveform simulation:
raised-cosine pulses with Gaussian noise of variance 1/(2·GSNR_lin), timing
jitter σ_t = PMD/√3, and optional amplitude variation from PDL. The approach
follows the time-domain digital-twin framing of OCATA
[[17]](../README.md#ref-17).

These are illustrative, and drawn from the OPM the twin reports at that
instant (the same `sample_service_opm` computation as the OPM endpoints and the
gNMI stream); they are not a substitute for DSP-level simulation.

## Known limitations

Stated plainly, because a twin whose approximations are undocumented cannot be
used for research.

| Area | What TwinLight does | What the literature does | Severity |
|------|---------------------|--------------------------|----------|
| **EDFA reservoir** | Exponential step response (Bononi & Rusch Eq. 19/29) with asymmetric τ_add/τ_drop; the peak is the saturated amplifier's swing, reached at the event and relaxing to the AGC set point with τ_e/M | Full ODE integration (their Eq. 5) including spectral hole burning and gain clamping, and the AGC loop's own response | Low — the step response is accurate for add/drop events; the full ODE would matter for fast repeated events, and an AGC loop faster than the reservoir would cut the peak below the saturated swing |
| **EDFA excursion visibility** | τ_e is 10–100 µs, so a wall-clock poll essentially always samples the relaxed state and the model reads ~0 dB between events | Same physics — this *is* what AGC does | Low, but easy to mistake for an inactive model: to see the excursion you must sample near an add/drop, which the twin only produces on service create/delete |
| **EDFA excursion magnitude** | 10·log10(N_before/N_after) per run of amplifiers with the same event record, the runs added; N counts the lit lightpaths through the amplifier, under both backends | Sun *et al.* 1997: the same ratio for a saturated amplifier, with spectral hole burning and gain tilt adding channel-dependent terms | Low — two links whose loads change by the same counts at the same event are taken for one run, which can undercount a route whose companions differ; under GNPy the QoT baseline assumes the full comb while the reservoir sees only the lit lightpaths, so its excursions are those of a line without loading channels |
| **EGN kernel** | The incoherent GN model (Poggiolini 2014 Eq. 120/123) for the channel itself and each co-propagating lightpath, by default with the modulation-format correction of the cross-channel term (next row), over GNPy's designed amplifiers at their operating points and noise figures, each channel with GNPy's NF ripple, gain ripple and gain tilt at its own frequency ([§ Amplifiers over frequency](#egn-backend)); γ and \|β₂\| at the fiber's reference frequency, without the dispersion slope; every ROADM sets each channel's *signal* to its target; no ROADM or transceiver noise (GNPy adds none on these paths either: the adapter's transmitter is ideal) | GNPy evaluates the NLI of each channel at its own frequency, with the dispersion slope, and its ROADMs equalise signal plus accumulated noise, which leaves the signal below the target by the noise fraction | Low — with the plain GN model (`physics.nli_model: gn`) and the same load the backends agree within 0.05 dB on 80–160 km routes and 0.25 dB at 2,850 km, with or without amplifier ripple. The OSNR differs by a constant over the band (0.05 dB at 669 km and 0.15 dB at 2,850 km, from the ROADMs' equalisation), and the GSNR also varies by up to 0.1 dB over the band at 669 km (from the dispersion slope). With the correction the backends differ by it (0.2–0.35 dB at full load, [§ EGN backend](#egn-backend)). Before amplifier profiles, a detailed amplifier's NF and gain ripple added up to 0.39 dB of OSNR error across the band at 669 km. Before an earlier revision the self-channel term used π²/4 inside the asinh (≈2 dB too little NLI) and the boosters, connector losses and operating-gain NF were missing, which put EGN OSNR ~7 dB above GNPy |
| **Modulation-format (EGN) correction** | Semrau 2019 Eq. 15 without ISRS, cross-channel term only (the XPM assumption), per pump and per co-propagation run: the single-span term once, only where the pump enters from its transmitter; the asymptotic term on every fiber (ñ = n); the single-span term scaled to L_eff²; the run's correction bounded at (5/6)\|Φ\| of the GN term. A pump that joins mid-route is treated as fully dispersed, whatever the dispersion it and the channel under test have accumulated; each fiber keeps its own parameters | Semrau and Poggiolini 2015 derive the correction for identical spans with every channel launched at the first span; the full EGN model (Carena 2014) also corrects the self-channel and multi-channel terms and needs a numerical integral per span count | Moderate at two spans, on short spans and for a dispersed pump that joins, low elsewhere — measured against direct quadrature of the cross-channel integrals (Semrau Eq. 4 with the exact single-span link function, and the GN reference formula over the same region), for QPSK pumps over identical 0.2 dB/km SSMF spans (`tests/test_physics/test_egn_correction.py::TestAgainstTheEgnIntegral` pins the single-pump figures). Summed over a full comb (32 pumps a side at 50 GHz) on 80 km spans, the corrected cross-channel NLI is 0.2 dB high at one span, 1.8 dB low at two (ñ = n counts the slope twice where the integral has grown by about one) and within 0.35 dB from three spans on; on 100 km spans it is within 0.85 dB at every span count. The plain GN model is 7.5 dB high at one span and 2.9 dB high at 20. Pump by pump the error is larger and of both signs. An adjacent (50 GHz) pump is 0.8–1.0 dB high at one span, 0.8–2.6 dB low at two and within 0.75 dB from five (80–120 km spans), and a pump 1.6 THz away is up to 3.4 dB high at five spans. A lightpath whose only neighbours are adjacent, over two to five spans, therefore gets up to 2.6 dB too little cross-channel NLI. On shorter spans the GN closed form is itself low (0.7 dB at 50 km, the lossy-span approximation of Poggiolini 2014 Eq. 123) and the correction is not, so from two spans on the corrected NLI of an adjacent pump is 2–4 dB low on 50 km spans and 0.7–3.4 dB low on 65 km spans. An adjacent pump that joins after m spans elsewhere and shares one span is over-corrected by 1.4 dB of its NLI for m = 3 and 2.0 dB for m = 10: a dispersed pump tends to a Gaussian signal, so the integral's correction fades with m, and the rule's does not. Semrau report 0.45 dB mean error of the closed form against split-step simulation, largest at few spans. With 0.2 dB/km SSMF the bound binds on spans under ~8 dB of loss (≈ 40 km; outside the asymptotic formula's range), and where ñ = n overshoots: on runs of two spans up to 73–86 km and three spans up to 57–65 km (adjacent to distant pumps). GNPy's design pads a span under 10 dB of loss at the fiber input, so on a designed network short spans carry little NLI (6 of CORONET's 870 spans are under 30 km, and are launched 6 dB lower). The joining-pump rule, the per-run treatment of heterogeneous spans and the bound are this twin's, not the papers' |
| **Phase noise (EEPN)** | Shieh & Ho Eq. 33–41, contributing ≈ −0.1 dB at 2150 km on CORONET | Same | None — implemented per the reference; the penalty scales with accumulated dispersion as Shieh & Ho predict |
| **PMD drift** | Each fiber's DGD (τᵢ ∝ √Lᵢ) drifts sinusoidally, ±10 % with a 90 s period, and the path DGD is their quadrature sum | Maxwell-distributed DGD with a stochastic drift process; field drift timescale is not universal | Low — the quadrature accumulation and the per-fiber magnitudes are right; the trajectory shape is an approximation, and on a long route the incoherent phases shrink the path's swing well below ±10 % |
| **PDL ensemble** | Deterministic incommensurate drift covers the alignment ensemble over time | Explicit Monte-Carlo over hinge alignments | Low — equivalent in the long run, and reproducible, but a short window is not a fair ensemble sample |
| **EDFA noise figure at runtime (GNPy)** | `nf_offset` adds a frequency-flat dB offset to the NF GNPy's equipment model computes, by folding it into the per-channel NF ripple (`Edfa._calc_nf`); the gain dependence of a variable-gain NF is kept. `nf0` is not a GNPy knob: `params.nf0` is an equipment-library input that propagation never reads. The EGN backend exposes the band-average NF itself as `nf0`. A write replaces the equipment model's `nf_avg` at the operating gain, the model's NF ripple still applies per channel on top of it, and a read returns the band average | An ageing amplifier's NF rises by a different amount across the band and with gain | Low — a flat offset is the usual first-order model of NF degradation; the equipment model's `nf_min`/`nf_max`/`nf0` are not runtime-mutable |
| **Post-FEC BER, threshold model** | A step at the configured pre-FEC BER limit; beyond it the input passes through | Measured waterfall per code | Low for planning, where the step is the convention; it says nothing about how close to the cliff a link is — read `q-factor-db` against the limit for that |
| **Post-FEC BER, hard-decision model** | Sklar's decoded symbol error rate, converted to bits at the channel ratio p/p_s | Sklar Ch. 8 converts at 2^(m−1)/(2^m − 1), treating wrong output symbols as random | Low — the channel ratio matches the published RS(255,239) coding gain; both ignore miscorrection and burst errors, and neither describes concatenated or soft-decision codes (CFEC, oFEC) |
| **Soft-decision post-FEC BER** | GMI and NGMI are reported but not mapped to a post-FEC BER | Per-code NGMI threshold or waterfall (Alvarado *et al.* 2015) | Known gap — needs per-code NGMI data, which specifications rarely publish |
| **Admission thresholds** | Required GSNRs sit at pre-FEC BERs of 3.9e-3 (QPSK), 6.6e-3 (16QAM), 6.1e-3 (64QAM) | One FEC limit for every format: 8.5 / 15.2 / 21.1 dB at 3.8e-3 | **Moderate** — 16QAM and 64QAM admission is 0.6–0.7 dB optimistic against the 7% HD-FEC limit, absorbed by the default 1.5 dB `qot_margin_db`. The values are unchanged so admission behaves as before |
| **Line load** | GNPy: every channel on the fully loaded SI comb. EGN: the admitted lightpaths, each in the fibers it shares with the channel under test, up to the first failed fiber of its route (the transmitter still emits; the cut stops the light); a lightpath outside its amplifier band counts nowhere. Under EGN an amplifier's gain profile (ripple and tilt) is nevertheless that of the fully loaded line. GNPy normalises the profile over the channels it is given, and the EGN backend gives it the SI comb within the band of the link's amplifiers, at the powers the comb has there, once per link. GNPy's comb also holds the channel under test, in place of the SI channels its slot overlaps | Network-wide propagation of the actual spectrum, with each amplifier's gain normalised over the channels actually lit | Low — the GNPy number is the worst case the line is designed for; the EGN number follows the network's load. At full load the two agree with the plain GN model (`physics.nli_model: gn`), and differ by the modulation-format correction with it. The comb's normalisation leaves a channel off the SI comb, where GNPy's comb differs, within 0.04 dB of GNPy with a 3 dB tilt target (195.45 THz, 350 GHz past the comb) and within the residual of the **EGN kernel** row with ripple alone. GNPy's normalisation also counts the noise a channel carries in its power, the EGN backend only the signal |
| **Environmental loss drift** | Every span's loss changes by dα/dT·ΔT at the route's mean span length; the amplifiers hold their output power, so the OSNR loses that δ and the GSNR its ASE share of it; the NF's dependence on the amplifier's gain is ignored; dα/dT has no recorded source | Per-span temperatures and lengths, each amplifier's own ASE share and NF at its new gain | Low — δ is ≈0.1 dB per 100 km span for 5 °C; with unequal spans the mean-length δ weights every amplifier's ASE equally, and the coefficient itself is uncited |
| **Thermal CD coefficient** | dD/dT = −0.0015 ps/(nm·km·°C) for every fiber | Kato *et al.* 2000 measure −0.0005 to −0.0038 ps/(nm·km·°C) across fiber types, set by the dispersion slope, with no G.652 value | Low — the default is inside their range, not a G.652 measurement; the CD swing it gives (≈0.75 ps/nm per 100 km for 5 °C) is far below what a coherent DSP compensates |
| **Spectral scope** | C-band only | C+L, multi-band | Known gap — the grid is parameterised but the physics is not |
| **Filtering / ROADM penalties** | Not modelled beyond PDL | Cascaded filter narrowing penalties | Known gap |
| **BER conversion** | Textbook Gaussian approximation per format | Curri 2022 uses measured back-to-back thresholds | Low — standard practice |

## Validating changes

Physics changes are covered by `tests/test_physics/`, which asserts behaviour
rather than snapshot values: monotonicity in the right direction, correct
timescales, deterministic reproducibility from the UID seeds, and correct
GSNR/OSNR track routing. When adding a model, add the equivalent assertions —
a test pinning a magic number is worth much less than one pinning the physics.

[ong]: https://github.com/carlosnatalino/optical-networking-gym
