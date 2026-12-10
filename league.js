/* Lifetime for another league (a saved league picked in the Rumble Hub): the same numbers as scripts/update.py, worked out in the browser
 * from Sleeper (DTFLeague.raw, /shell/league-data.js) instead of read from data/standings.json. Every season is live: regular season only,
 * completed weeks only, Rumbles = +1 per team outscored plus 9 for the head-to-head win. Names are Sleeper display names. */
(function () {
  'use strict';
  var BONUS = 9, DEFAULT_REGULAR_WEEKS = 14;
  function pts(m) { var p = m.custom_points != null ? m.custom_points : m.points; return p == null ? null : Math.round(Number(p) * 100) / 100; }
  function r2(x) { return Math.round(x * 100) / 100; }
  function regularWeeks(l) { var s = Number((l.settings || {}).playoff_week_start || 0); return s > 1 ? s - 1 : DEFAULT_REGULAR_WEEKS; }
  function completedWeeks(l, state, year) {
    var total = regularWeeks(l), last = (l.settings || {}).last_scored_leg, done = last == null ? total : Math.min(Number(last), total);
    var cur = Number(state.league_season || state.season);
    if (cur === year && (state.season_type || 'regular') === 'regular') done = Math.min(done, Math.max(Number(state.week) - 1, 0));   // the week in progress never counts
    return { total: total, done: Math.max(done, 0) };
  }
  function names(raw) {
    var u = {}, out = {}; raw.users.forEach(function (x) { u[x.user_id] = x; });
    raw.rosters.forEach(function (r) { var x = u[r.owner_id]; out[r.roster_id] = (x && x.display_name) || ('Team ' + r.roster_id); });
    return out;
  }
  function liveSeason(raw, year, state) {
    var cw = completedWeeks(raw.league, state, year), nm = names(raw), n = raw.rosters.length, acc = {}, played = 0;
    Object.keys(nm).forEach(function (rid) { acc[rid] = { name: nm[rid], w: 0, l: 0, pf: 0, pa: 0, fw: 0, fl: 0 }; });
    for (var w = 1; w <= cw.done; w++) {
      var wk = raw.weeks[w - 1];
      if (!wk || wk.length < n || wk.some(function (m) { return pts(m) == null; })) break;
      played++;
      var p = {}, byM = {};
      wk.forEach(function (m) { p[m.roster_id] = pts(m); (byM[m.matchup_id] = byM[m.matchup_id] || []).push(m.roster_id); });
      Object.keys(p).forEach(function (rid) {
        var beaten = 0; Object.keys(p).forEach(function (o) { if (o !== rid && p[o] < p[rid]) beaten++; });
        acc[rid].fw += beaten; acc[rid].fl += (n - 1) - beaten; acc[rid].pf += p[rid];
      });
      Object.keys(byM).forEach(function (mid) {
        var pair = byM[mid]; if (mid === 'null' || mid === 'undefined' || pair.length !== 2) return;
        var a = pair[0], b = pair[1]; acc[a].pa += p[b]; acc[b].pa += p[a];
        if (p[a] > p[b]) { acc[a].w++; acc[b].l++; } else if (p[b] > p[a]) { acc[b].w++; acc[a].l++; }
      });
    }
    var rows = Object.keys(acc).map(function (k) { var r = acc[k]; r.pf = r2(r.pf); r.pa = r2(r.pa); return r; });
    return { teams: n, weeks: played, weeks_total: cw.total, order: 'rumbles', rows: rows };
  }
  function rankDesc(v) { var s = v.map(function (x) { return x == null ? -Infinity : x; }); return s.map(function (x) { return 1 + s.filter(function (o) { return o > x; }).length; }); }
  function rankAsc(v) { return v.map(function (x) { return 1 + v.filter(function (o) { return o < x; }).length; }); }
  function derive(rows, mxs) {
    rows.forEach(function (r, i) {
      var mx = mxs[i], g = r.w + r.l, f = r.fw + r.fl;
      r.rumbles = r.fw + BONUS * r.w; r.rumble_pct = mx ? r.rumbles / mx : null; r.h2h_pct = g ? r.w / g : null; r.field_pct = f ? r.fw / f : null;
      r.luck = r.h2h_pct != null && r.field_pct != null ? r.h2h_pct - r.field_pct : null;
    });
    [['rumble_rank', rankDesc(rows.map(function (r) { return r.rumbles; }))], ['pf_rank', rankDesc(rows.map(function (r) { return r.pf; }))], ['pa_rank', rankAsc(rows.map(function (r) { return r.pa; }))],
      ['h2h_w_rank', rankDesc(rows.map(function (r) { return r.w; }))], ['field_rank', rankDesc(rows.map(function (r) { return r.field_pct; }))], ['field_pct_rank', rankDesc(rows.map(function (r) { return r.field_pct; }))]].forEach(function (kv) {
      rows.forEach(function (r, i) { r[kv[0]] = kv[1][i]; });
    });
  }
  var DELTAS = ['rumble_rank_delta', 'pf_rank_delta', 'h2h_w_rank_delta', 'field_rank_delta', 'field_pct_rank_delta'];
  function finish(year, s) {
    var n = s.teams, rows = s.rows.map(function (r) { return Object.assign({}, r); });
    derive(rows, rows.map(function (r) { return n > 1 ? Math.round((r.fw + r.fl) / (n - 1)) * (n + BONUS - 1) : 0; }));
    rows.sort(function (a, b) { return b.rumbles - a.rumbles || b.pf - a.pf; });
    rows.forEach(function (r) { DELTAS.forEach(function (k) { r[k] = null; }); });
    return { season: Number(year), teams: n, weeks_played: s.weeks, weeks_total: s.weeks_total, order: s.order, complete: s.weeks >= s.weeks_total, rows: rows };
  }
  function allTime(seasons) {
    var agg = {};
    seasons.forEach(function (s) {
      var n = s.teams;
      s.rows.forEach(function (r) {
        var a = agg[r.name] = agg[r.name] || { name: r.name, w: 0, l: 0, pf: 0, pa: 0, fw: 0, fl: 0, mx: 0 };
        ['w', 'l', 'fw', 'fl', 'pf', 'pa'].forEach(function (k) { a[k] += r[k]; });
        a.mx += n > 1 ? Math.round((r.fw + r.fl) / (n - 1)) * (n + BONUS - 1) : 0;
      });
    });
    var rows = Object.keys(agg).map(function (k) { var a = agg[k]; a.pf = r2(a.pf); a.pa = r2(a.pa); return a; });
    derive(rows, rows.map(function (r) { return r.mx; }));
    rows.forEach(function (r) { delete r.mx; DELTAS.forEach(function (k) { r[k] = null; }); });
    rows.sort(function (a, b) { return b.rumbles - a.rumbles || b.pf - a.pf; });
    return rows;
  }
  // decided games of a finished season's winners bracket
  function playoffGames(raw, year) {
    var l = raw.league, br = raw.bracket || [], nm = names(raw), pws = Number((l.settings || {}).playoff_week_start || 0);
    if (l.status !== 'complete' || !br.length) return [];
    var last = Math.max.apply(null, br.map(function (m) { return Number(m.r) || 0; }));
    function label(m) { var r = Number(m.r) || 0; if (r && r === last) return m.p === 3 ? '3rd-place game' : 'Championship'; return ({ 1: 'Semifinal', 2: 'Quarterfinal' })[last - r] || (r ? 'Round ' + r : 'Playoffs'); }
    var out = [];
    br.forEach(function (m) {
      if (m.w == null || m.l == null || !(m.w in nm) || !(m.l in nm)) return;
      var week = pws && m.r ? pws + Number(m.r) - 1 : null, p = {};
      if (week && raw.weeks[week - 1]) raw.weeks[week - 1].forEach(function (x) { p[x.roster_id] = pts(x); });
      out.push({ season: year, week: week, round: label(m), winner: nm[m.w], loser: nm[m.l], winner_score: p[m.w] != null ? p[m.w] : null, loser_score: p[m.l] != null ? p[m.l] : null });
    });
    return out;
  }
  window.DTFLifetime = {
    build: function (raw, leagueName) {
      var seasons = [], games = [];
      raw.order.forEach(function (y) {
        var s = raw.seasons[y], ls = liveSeason(s, Number(y), raw.state);
        if (ls.weeks > 0) seasons.push(finish(y, ls));
        playoffGames(s, Number(y)).forEach(function (g) { games.push(g); });
      });
      seasons.sort(function (a, b) { return b.season - a.season; });
      games.sort(function (a, b) { return a.season - b.season || (a.week || 0) - (b.week || 0); });
      var asc = seasons.slice().reverse();
      var out = { generated_at: new Date().toISOString(), league_name: leagueName, seasons: seasons };
      if (games.length) out.playoff_games = games;
      out.all_time = { first_season: asc.length ? asc[0].season : null, last_season: asc.length ? asc[asc.length - 1].season : null, field_min_seasons: 1, field_rank_version: 2, rows: allTime(asc) };
      return out;
    }
  };
})();
