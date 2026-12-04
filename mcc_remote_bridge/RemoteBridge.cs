// mcc-remote-bridge: an MCC 2.0 (DMCBK) source plugin that opens a local HTTP + WebSocket
// control surface so external programs (for example an AstrBot plugin) can watch the live
// session and steer the Minecraft client: status snapshots, chat, commands, movement,
// interaction, inventory, connect/disconnect, and pushed chat/event streams.
//
// Auth model: an optional shared token (X-Bridge-Token header or ?token= query). With no
// token configured only loopback clients are accepted unless AllowNonLoopback is true.
//
// The plugin never blocks the session loop: game reads run on the HTTP/ws worker tasks and
// push work runs on its own background task, all shut down through DeactivateAsync.

using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using DMCBK.Core;
using DMCBK.Core.Commands;
using DMCBK.PluginSdk;
using Microsoft.Extensions.Logging;
using Umpk.Client;
using Umpk.Client.Actions;
using Umpk.Client.Events;
using Umpk.Geometry;
using Umpk.Pathfinding.Goals;

public sealed class RemoteBridge : IPlugin
{
    private const string PluginId = "mcc-remote-bridge";
    private const string PluginVersion = "1.0.4";

    private PluginContext _context = null!;
    private BridgeSettings _settings = new();
    private readonly object _gate = new();

    private HttpListener? _listener;
    private CancellationTokenSource? _lifecycleCts;
    private Task? _acceptTask;
    private Task? _statusTask;

    private readonly List<BridgeWsClient> _wsClients = new();
    private readonly Queue<ChatLine> _chatLog = new();
    private readonly List<IDisposable> _sessionSubscriptions = new();

    private string? _lastDimension;
    private string? _lastDisconnectReason;
    private long _broadcastSeq;

    public void Configure(PluginDescriptor descriptor)
    {
        descriptor.Id = PluginId;
        descriptor.Version = PluginVersion;
        descriptor.WithSettings<BridgeSettings>();
    }

    public Task ActivateAsync(PluginContext context)
    {
        _context = context;
        _settings = context.Settings.Load<BridgeSettings>();

        context.ConfigurationReloaded += (_, _) =>
        {
            _settings = context.Settings.Load<BridgeSettings>();
            context.Logger.LogInformation("Remote bridge settings reloaded (port {0}).", _settings.Port);
        };

        context.SessionStarted += OnSessionStarted;
        context.SessionEnded += OnSessionEnded;
        context.Client.StatusChanged += OnStatusChanged;

        if (context.CurrentSession is { } live)
            AttachSession(live);

        if (StartListener())
        {
            StartStatusLoop();
            context.Logger.LogInformation(
                "Remote bridge {0} listening on http://{1}:{2}/ (auth {3}).",
                PluginVersion, _settings.BindHost, _settings.Port, _settings.AuthToken.Length > 0 ? "token" : "loopback");
        }
        return Task.CompletedTask;
    }

    public async Task DeactivateAsync(CancellationToken cancellationToken)
    {
        _context.SessionStarted -= OnSessionStarted;
        _context.SessionEnded -= OnSessionEnded;
        _context.Client.StatusChanged -= OnStatusChanged;
        DetachSession();

        _lifecycleCts?.Cancel();
        try
        {
            if (_acceptTask is { } accept)
                await accept.WaitAsync(TimeSpan.FromSeconds(3), CancellationToken.None).ConfigureAwait(false);
        }
        catch (Exception ex) when (ex is TimeoutException or OperationCanceledException or ObjectDisposedException)
        {
            // Listener teardown races are expected here; the process may be exiting.
        }

        if (_listener is { } listener)
        {
            try { listener.Close(); } catch { /* already gone */ }
            _listener = null;
        }

        await CloseAllWebSocketsAsync(cancellationToken).ConfigureAwait(false);
        _context.Logger.LogInformation("Remote bridge stopped.");
    }

    // ---------------------------------------------------------------- sessions

    private void OnSessionStarted(object? sender, SessionScopeEventArgs args) => AttachSession(args.Session);

    private void OnStatusChanged(object? sender, ClientStatusChangedEventArgs e)
    {
        if (e.Current == ClientStatus.Disconnected)
        {
            string? reason;
            try
            {
                string? kind = e.Disconnect?.Kind.ToString();
                string? message = e.Disconnect?.Message?.ToPlainText(_context.Client.Translations);
                reason = string.IsNullOrEmpty(message) ? kind : $"{kind}: {message}";
            }
            catch
            {
                reason = e.Disconnect?.Kind.ToString();
            }
            Volatile.Write(ref _lastDisconnectReason, reason);
        }

        Publish(new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["type"] = "client_status",
            ["ts"] = Now(),
            ["status"] = e.Current.ToString(),
            ["previous"] = e.Previous.ToString(),
            ["reason"] = Volatile.Read(ref _lastDisconnectReason),
        });
    }

    private void OnSessionEnded(object? sender, EventArgs args)
    {
        DetachSession();
        Publish(new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["type"] = "session_ended",
            ["ts"] = Now(),
            ["reason"] = Volatile.Read(ref _lastDisconnectReason),
        });
    }

    private void AttachSession(ISessionScope session)
    {
        lock (_gate)
            DetachSessionCore();

        _lastDisconnectReason = null;

        _sessionSubscriptions.Add(session.Events.Subscribe<ChatMessageReceived>(message =>
            Task.Run(() => OnChatMessage(message))));
        _sessionSubscriptions.Add(session.Events.Subscribe<Died>(_ =>
            Publish(new Dictionary<string, object?>(StringComparer.Ordinal)
            {
                ["type"] = "death",
                ["ts"] = Now(),
                ["position"] = JsonPosition(TryGetPosition()),
            })));
        _sessionSubscriptions.Add(session.Events.Subscribe<Respawned>(_ =>
            Publish(new Dictionary<string, object?>(StringComparer.Ordinal)
            {
                ["type"] = "respawned",
                ["ts"] = Now(),
            })));
        _sessionSubscriptions.Add(session.Events.Subscribe<GameModeChanged>(e =>
            Publish(new Dictionary<string, object?>(StringComparer.Ordinal)
            {
                ["type"] = "gamemode",
                ["ts"] = Now(),
                ["gamemode"] = e.GameMode.ToString(),
            })));

        Publish(new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["type"] = "session_started",
            ["ts"] = Now(),
            ["username"] = SafeUsername(),
        });
    }

    private void DetachSession()
    {
        lock (_gate)
            DetachSessionCore();
    }

    private void DetachSessionCore()
    {
        foreach (IDisposable sub in _sessionSubscriptions)
        {
            try { sub.Dispose(); }
            catch { /* a disposed session subscription is fine */ }
        }
        _sessionSubscriptions.Clear();
    }

    // ---------------------------------------------------------------- HTTP listener

    private bool StartListener()
    {
        _lifecycleCts = new CancellationTokenSource();
        CancellationToken token = _lifecycleCts.Token;

        string host = string.IsNullOrWhiteSpace(_settings.BindHost) ? "127.0.0.1" : _settings.BindHost.Trim();
        var listener = new HttpListener();
        try
        {
            listener.Prefixes.Add($"http://{host}:{_settings.Port}/");
        }
        catch (Exception ex)
        {
            _context.Logger.LogError("Remote bridge cannot bind http://{0}:{1}/: {2}", host, _settings.Port, ex.Message);
            return false;
        }

        _listener = listener;
        try
        {
            listener.Start();
        }
        catch (Exception ex)
        {
            // Port in use, missing URL reservation, or another listener already bound.
            _context.Logger.LogError("Remote bridge failed to start on http://{0}:{1}/: {2}", host, _settings.Port, ex.Message);
            _listener = null;
            return false;
        }

        _acceptTask = Task.Run(() => AcceptLoopAsync(listener, token), token);
        return true;
    }

    private async Task AcceptLoopAsync(HttpListener listener, CancellationToken token)
    {
        while (!token.IsCancellationRequested)
        {
            HttpListenerContext ctx;
            try
            {
                ctx = await listener.GetContextAsync().ConfigureAwait(false);
            }
            catch (Exception) when (token.IsCancellationRequested)
            {
                return; // expected during shutdown
            }
            catch (ObjectDisposedException)
            {
                return;
            }

            _ = Task.Run(() => HandleRequestSafeAsync(ctx, token), CancellationToken.None);
        }
    }

    private static async Task WriteJsonAsync(HttpListenerResponse response, int statusCode, object payload)
    {
        response.StatusCode = statusCode;
        response.ContentType = "application/json; charset=utf-8";
        byte[] bytes = JsonSerializer.SerializeToUtf8Bytes(payload, JsonOpts);
        response.ContentLength64 = bytes.Length;
        await response.OutputStream.WriteAsync(bytes, CancellationToken.None).ConfigureAwait(false);
    }

    private async Task HandleRequestSafeAsync(HttpListenerContext ctx, CancellationToken token)
    {
        bool keepOpen = false;
        try
        {
            keepOpen = await HandleRequestAsync(ctx, token).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
        }
        catch (Exception ex)
        {
            _context.Logger.LogWarning("Remote bridge request {0} failed: {1}", ctx.Request.Url?.PathAndQuery, ex.Message);
            try
            {
                await WriteJsonAsync(ctx.Response, 500, Fail(ex.Message)).ConfigureAwait(false);
            }
            catch
            {
                // The connection may already be gone; nothing else to report.
            }
        }
        finally
        {
            if (!keepOpen)
            {
                // A completed WebSocket upgrade owns the connection; closing the
                // response here would kill the just-accepted socket.
                try { ctx.Response.Close(); } catch { }
            }
        }
    }

    private async Task<bool> HandleRequestAsync(HttpListenerContext ctx, CancellationToken token)
    {
        HttpListenerRequest req = ctx.Request;
        string path = (req.Url?.AbsolutePath ?? "/").TrimEnd('/');
        if (path.Length == 0)
            path = "/";

        if (!IsAuthorized(req))
        {
            await WriteJsonAsync(ctx.Response, 401, Fail("unauthorized")).ConfigureAwait(false);
            return false;
        }

        switch (path)
        {
            case "/":
            case "/health":
                await WriteJsonAsync(ctx.Response, 200, new Dictionary<string, object?>(StringComparer.Ordinal)
                {
                    ["ok"] = true,
                    ["plugin"] = PluginId,
                    ["version"] = PluginVersion,
                    ["in_session"] = _context.InSession,
                    ["client_status"] = SafeClientStatus(),
                }).ConfigureAwait(false);
                return false;

            case "/ws":
                if (req.IsWebSocketRequest)
                {
                    HttpListenerWebSocketContext wsCtx = await ctx.AcceptWebSocketAsync(null).ConfigureAwait(false);
                    _ = Task.Run(() => WebSocketLoopAsync(wsCtx.WebSocket, token), CancellationToken.None);
                    return true; // the accepted socket now owns the connection
                }
                await WriteJsonAsync(ctx.Response, 400, Fail("websocket upgrade required")).ConfigureAwait(false);
                return false;

            case "/status":
                await WriteJsonAsync(ctx.Response, 200, await BuildStatusAsync(token).ConfigureAwait(false)).ConfigureAwait(false);
                return false;

            case "/chatlog":
                await WriteJsonAsync(ctx.Response, 200, ChatLogPayload(ParseInt(req.QueryString["limit"], _settings.MaxLogLines))).ConfigureAwait(false);
                return false;

            case "/inventory":
                await WriteJsonAsync(ctx.Response, 200, await BuildInventoryAsync(token).ConfigureAwait(false)).ConfigureAwait(false);
                return false;

            case "/chat":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                string message = ReadString(body, "message");
                if (message.Length == 0)
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("message is required")).ConfigureAwait(false);
                    return false;
                }
                await WithGameAsync(async game => await game.Chat.SendAsync(message, token).ConfigureAwait(false), token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, new Dictionary<string, object?>(StringComparer.Ordinal)
                {
                    ["ok"] = true,
                    ["sent"] = message,
                }).ConfigureAwait(false);
                return false;
            }

            case "/command":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                string command = ReadString(body, "command");
                if (command.Length == 0)
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("command is required")).ConfigureAwait(false);
                    return false;
                }
                // SendAsync routes a leading slash into the command path, exactly like typing it.
                string withSlash = command.StartsWith('/') ? command : "/" + command;
                await WithGameAsync(async game => await game.Chat.SendAsync(withSlash, token).ConfigureAwait(false), token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, new Dictionary<string, object?>(StringComparer.Ordinal)
                {
                    ["ok"] = true,
                    ["sent"] = withSlash,
                }).ConfigureAwait(false);
                return false;
            }

            case "/host":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                string input = ReadString(body, "input");
                if (input.Length == 0)
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("input is required")).ConfigureAwait(false);
                    return false;
                }
                InputRouting routing = await _context.Client.Commands.HandleInputAsync(input, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, RoutingPayload(routing)).ConfigureAwait(false);
                return false;
            }

            case "/connect":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                string target = ReadString(body, "server");
                // MCC's slash-mode dispatcher needs the leading slash; a bare
                // "connect ..." line would be treated as chat and dropped.
                string input = target.Length == 0 ? "/reco" : $"/connect {target}";
                InputRouting routing = await _context.Client.Commands.HandleInputAsync(input, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, RoutingPayload(routing)).ConfigureAwait(false);
                return false;
            }

            case "/disconnect":
            {
                // 语义是"断开会话但 MCC 保持运行"。MCC 2.0 没有 /disconnect 命令，
                // Client.StopAsync 会停掉整个客户端（连带停用插件、关闭桥接监听），
                // 会话工厂又是 internal。用 UMPK 客户端的 DisconnectAsync 做一次
                // 干净的本地断开：会话结束，客户端与插件保持存活。
                try
                {
                    ISessionScope? session = _context.CurrentSession;
                    if (session is null)
                    {
                        await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                        return false; // 本就未连接
                    }
                    await session.Client.DisconnectAsync(token).ConfigureAwait(false);
                    await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                }
                catch (Exception ex)
                {
                    await WriteJsonAsync(ctx.Response, 500, Fail(ex.Message)).ConfigureAwait(false);
                }
                return false;
            }

            case "/look":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                bool hasYaw = body.TryGetProperty("yaw", out JsonElement yawEl);
                bool hasPitch = body.TryGetProperty("pitch", out JsonElement pitchEl);
                bool hasX = body.TryGetProperty("x", out JsonElement xEl);
                bool hasY = body.TryGetProperty("y", out JsonElement yEl);
                bool hasZ = body.TryGetProperty("z", out JsonElement zEl);
                bool hasYawPitch = hasYaw && hasPitch
                    && yawEl.ValueKind is JsonValueKind.Number && pitchEl.ValueKind is JsonValueKind.Number;
                bool hasTarget = hasX && hasY && hasZ
                    && xEl.ValueKind is JsonValueKind.Number && yEl.ValueKind is JsonValueKind.Number && zEl.ValueKind is JsonValueKind.Number;
                if (!hasYawPitch && !hasTarget)
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("need yaw+pitch or x+y+z")).ConfigureAwait(false);
                    return false;
                }
                await WithGameAsync(async game =>
                {
                    if (hasTarget)
                    {
                        var target = new Vec3d(xEl.GetDouble(), yEl.GetDouble(), zEl.GetDouble());
                        await game.Movement.LookAtAsync(target, token).ConfigureAwait(false);
                    }
                    else
                    {
                        await game.Movement.SetRotationAsync(
                            (float)yawEl.GetDouble(), (float)pitchEl.GetDouble(), token).ConfigureAwait(false);
                    }
                }, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/move":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                if (!TryReadVec(body, out double mx, out double my, out double mzv))
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("need numeric x+y+z")).ConfigureAwait(false);
                    return false;
                }
                var target = new Vec3d(mx, my, mzv);
                await WithGameAsync(async game => await game.Movement.MoveToAsync(target, token).ConfigureAwait(false), token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/nav":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                if (!TryReadVec(body, out double nx, out double ny, out double nz))
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("need numeric x+y+z")).ConfigureAwait(false);
                    return false;
                }
                int range = ReadInt(body, "range", 0);
                await WithGameAsync(async game =>
                {
                    IGoal goal = range > 0
                        ? new GoalNear((int)nx, (int)ny, (int)nz, range)
                        : new GoalBlock((int)nx, (int)ny, (int)nz);
                    await game.Movement.NavigateAsync(goal, token).ConfigureAwait(false);
                }, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/dig":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                if (!TryReadBlock(body, out BlockPos pos))
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("need integer x+y+z")).ConfigureAwait(false);
                    return false;
                }
                await WithGameAsync(async game =>
                {
                    await LookAtBlockAsync(game, pos, token).ConfigureAwait(false);
                    await game.World.DigBlockAsync(pos, Direction.Up, token).ConfigureAwait(false);
                }, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/use":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                if (!TryReadBlock(body, out BlockPos pos))
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("need integer x+y+z")).ConfigureAwait(false);
                    return false;
                }
                await WithGameAsync(async game =>
                {
                    await LookAtBlockAsync(game, pos, token).ConfigureAwait(false);
                    var cursor = new Vec3d(0.5, 0.5, 0.5);
                    await game.World.PlaceBlockAsync(pos, Direction.Up, cursor, Hand.Main, token).ConfigureAwait(false);
                }, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/attack":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                await WithGameAsync(async game =>
                {
                    if (body.TryGetProperty("entity_id", out JsonElement idEl) && idEl.ValueKind is JsonValueKind.Number)
                    {
                        await game.Entities.AttackAsync(idEl.GetInt32(), token).ConfigureAwait(false);
                        return;
                    }
                    double radius = ReadDouble(body, "radius", 4.0);
                    EntitySnapshot? nearest = await game.Entities.NearestAsync(radius, token).ConfigureAwait(false);
                    if (nearest is null)
                        throw new InvalidOperationException("no entity in range");
                    await game.Entities.AttackAsync(nearest.Id, token).ConfigureAwait(false);
                }, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/respawn":
            {
                await WithGameAsync(async game => await game.Player.RespawnAsync(token).ConfigureAwait(false), token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/slot":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                int slot = ReadInt(body, "slot", -1);
                if (slot < 0 || slot > 8)
                {
                    await WriteJsonAsync(ctx.Response, 400, Fail("slot must be 0..8")).ConfigureAwait(false);
                    return false;
                }
                await WithGameAsync(async game => await game.Inventory.SelectHeldSlotAsync(slot, token).ConfigureAwait(false), token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/sneak":
            case "/sprint":
            {
                JsonElement body = await ReadJsonBodyAsync(req).ConfigureAwait(false);
                bool on = ReadBool(body, "on", true);
                await WithGameAsync(async game =>
                {
                    if (path == "/sneak")
                        await game.Movement.SetSneakingAsync(on, token).ConfigureAwait(false);
                    else
                        await game.Movement.SetSprintingAsync(on, token).ConfigureAwait(false);
                }, token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            case "/swing":
            {
                await WithGameAsync(async game => await game.Movement.SwingAsync(token).ConfigureAwait(false), token).ConfigureAwait(false);
                await WriteJsonAsync(ctx.Response, 200, OkPayload()).ConfigureAwait(false);
                return false;
            }

            default:
                await WriteJsonAsync(ctx.Response, 404, Fail("unknown path " + path)).ConfigureAwait(false);
                return false;
        }
    }

    // ---------------------------------------------------------------- status

    private void StartStatusLoop()
    {
        CancellationToken token = _lifecycleCts!.Token;
        int interval = Math.Clamp(_settings.StatusIntervalMs, 250, 60000);
        _statusTask = Task.Run(async () =>
        {
            while (!token.IsCancellationRequested)
            {
                try
                {
                    await Task.Delay(interval, token).ConfigureAwait(false);
                    bool hasWatchers;
                    lock (_gate)
                        hasWatchers = _wsClients.Count > 0;
                    if (!hasWatchers)
                        continue;
                    Dictionary<string, object?> snapshot = await BuildStatusAsync(token).ConfigureAwait(false);
                    snapshot["type"] = "status";
                    Publish(snapshot);
                }
                catch (OperationCanceledException)
                {
                    return;
                }
                catch (Exception ex)
                {
                    _context.Logger.LogDebug("Remote bridge status tick skipped: {0}", ex.Message);
                }
            }
        }, token);
    }

    private async Task<Dictionary<string, object?>> BuildStatusAsync(CancellationToken token)
    {
        var payload = new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["ts"] = Now(),
            ["seq"] = Interlocked.Increment(ref _broadcastSeq),
            ["connected"] = _context.InSession,
            ["client_status"] = SafeClientStatus(),
            ["username"] = SafeUsername(),
            ["server"] = null,
            ["self"] = null,
            ["players"] = Array.Empty<object>(),
            ["disconnect_reason"] = Volatile.Read(ref _lastDisconnectReason),
        };

        if (!_context.InSession)
            return payload;

        try
        {
            GameApi game = _context.Game;

            PlayerStatus status = await game.Player.GetStatusAsync(token).ConfigureAwait(false);
            payload["self"] = new Dictionary<string, object?>(StringComparer.Ordinal)
            {
                ["health"] = Round(status.Health, 1),
                ["food"] = status.Food,
                ["saturation"] = Round(status.Saturation, 1),
                ["xp_level"] = status.ExperienceLevel,
                ["xp_progress"] = Round(status.ExperienceProgress, 3),
                ["gamemode"] = status.GameMode,
                ["position"] = JsonPosition(status.Position),
                ["yaw"] = Round(TryGetSelf(s => s.Yaw), 1),
                ["pitch"] = Round(TryGetSelf(s => s.Pitch), 1),
                ["on_ground"] = status.OnGround,
                ["has_spawned"] = status.HasSpawned,
                ["dimension"] = Volatile.Read(ref _lastDimension),
            };

            try
            {
                SessionInfoSnapshot info = await game.Session.GetInfoAsync(token).ConfigureAwait(false);
                payload["server"] = new Dictionary<string, object?>(StringComparer.Ordinal)
                {
                    ["host"] = info.Host,
                    ["port"] = info.Port,
                    ["version"] = info.VersionName,
                    ["brand"] = info.Brand,
                    ["latency_ms"] = info.ObservedLatencyMs,
                    ["tps"] = info.TpsEstimate is { } tps ? Round(tps, 2) : null,
                };
            }
            catch (Exception ex)
            {
                _context.Logger.LogDebug("Remote bridge session info unavailable: {0}", ex.Message);
            }

            try
            {
                DimensionInfo? dimension = await game.World.GetDimensionAsync(token).ConfigureAwait(false);
                if (dimension is not null)
                    Volatile.Write(ref _lastDimension, dimension.DimensionName);
            }
            catch
            {
                // Terrain tracking can be off; dimension stays whatever we last saw.
            }

            try
            {
                TabListSnapshot tab = await game.Player.GetTabListAsync(token).ConfigureAwait(false);
                payload["players"] = tab.Entries
                    .Take(100)
                    .Select(e => new Dictionary<string, object?>(StringComparer.Ordinal)
                    {
                        ["name"] = e.Name,
                        ["gamemode"] = e.GameMode?.ToString(),
                        ["latency"] = e.Latency,
                    })
                    .ToArray();
            }
            catch (Exception ex)
            {
                _context.Logger.LogDebug("Remote bridge tab list unavailable: {0}", ex.Message);
            }
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            payload["error"] = ex.Message;
        }

        return payload;
    }

    private async Task<Dictionary<string, object?>> BuildInventoryAsync(CancellationToken token)
    {
        var payload = new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["ts"] = Now(),
            ["connected"] = _context.InSession,
            ["held_slot"] = null,
            ["cursor"] = null,
            ["slots"] = Array.Empty<object>(),
        };
        if (!_context.InSession)
            return payload;
        return await WithGameAsync(async game =>
        {
            PlayerInventorySnapshot inv = await game.Inventory.GetPlayerInventoryAsync(token).ConfigureAwait(false);
            payload["held_slot"] = inv.HeldSlot;
            payload["cursor"] = JsonItem(inv.Cursor, -1);
            var slots = new List<object?>(inv.Slots.Count);
            for (int i = 0; i < inv.Slots.Count; i++)
                slots.Add(JsonItem(inv.Slots[i], i));
            payload["slots"] = slots;
            return payload;
        }, token).ConfigureAwait(false);
    }

    private Dictionary<string, object?> ChatLogPayload(int limit)
    {
        lock (_gate)
        {
            IEnumerable<ChatLine> take = _chatLog.Skip(Math.Max(0, _chatLog.Count - limit));
            return new Dictionary<string, object?>(StringComparer.Ordinal)
            {
                ["ok"] = true,
                ["lines"] = take.Select(l => new Dictionary<string, object?>(StringComparer.Ordinal)
                {
                    ["ts"] = l.Ts,
                    ["kind"] = l.Kind,
                    ["sender"] = l.Sender,
                    ["text"] = l.Text,
                }).ToArray(),
            };
        }
    }

    // ---------------------------------------------------------------- chat push

    private void OnChatMessage(ChatMessageReceived message)
    {
        string? text;
        try
        {
            text = message.Message.ToPlainText(_context.Client.Translations);
        }
        catch
        {
            try { text = message.Body?.ToPlainText(_context.Client.Translations); }
            catch { text = null; }
        }
        if (string.IsNullOrEmpty(text))
            return;

        string kind = ChatKind.Unknown.ToString();
        string? sender = null;
        try
        {
            ClassifiedChat classified = _context.Chat.Classify(message);
            kind = classified.Kind.ToString();
            sender = classified.Sender;
        }
        catch
        {
            // Classification is advisory; the raw text above still goes out.
        }

        var line = new ChatLine(Now(), kind, sender, text);
        lock (_gate)
        {
            _chatLog.Enqueue(line);
            while (_chatLog.Count > Math.Max(10, _settings.MaxLogLines))
                _chatLog.Dequeue();
        }

        Publish(new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["type"] = "chat",
            ["ts"] = line.Ts,
            ["kind"] = line.Kind,
            ["sender"] = line.Sender,
            ["text"] = line.Text,
        });
    }

    // ---------------------------------------------------------------- websockets

    private async Task WebSocketLoopAsync(WebSocket socket, CancellationToken token)
    {
        var client = new BridgeWsClient(socket);
        lock (_gate)
            _wsClients.Add(client);

        await SendAsync(client, new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["type"] = "hello",
            ["plugin"] = PluginId,
            ["version"] = PluginVersion,
            ["in_session"] = _context.InSession,
            ["ts"] = Now(),
        }, token).ConfigureAwait(false);

        var buffer = new byte[4096];
        try
        {
            while (!token.IsCancellationRequested && socket.State == WebSocketState.Open)
            {
                WebSocketReceiveResult result = await socket.ReceiveAsync(new ArraySegment<byte>(buffer), token).ConfigureAwait(false);
                if (result.MessageType == WebSocketMessageType.Close)
                {
                    await socket.CloseAsync(WebSocketCloseStatus.NormalClosure, "bye", CancellationToken.None).ConfigureAwait(false);
                    break;
                }
                // The bridge only pushes; inbound frames (pings) are drained and ignored.
            }
        }
        catch
        {
            // A dropped viewer just disappears from the list below.
        }
        finally
        {
            lock (_gate)
                _wsClients.Remove(client);
            client.Dispose();
        }
    }

    private void Publish(Dictionary<string, object?> payload)
    {
        string json = JsonSerializer.Serialize(payload, JsonOpts);
        // Session event callbacks must stay short: hand the network fan-out to the pool.
        Task.Run(async () =>
        {
            List<BridgeWsClient> targets;
            lock (_gate)
                targets = _wsClients.ToList();
            foreach (BridgeWsClient client in targets)
                await SendAsync(client, json, CancellationToken.None).ConfigureAwait(false);
        });
    }

    private async Task SendAsync(BridgeWsClient client, Dictionary<string, object?> payload, CancellationToken token)
        => await SendAsync(client, JsonSerializer.Serialize(payload, JsonOpts), token).ConfigureAwait(false);

    private async Task SendAsync(BridgeWsClient client, string json, CancellationToken token)
    {
        if (!await client.Gate.WaitAsync(0, token).ConfigureAwait(false))
            return; // A busy viewer skips this frame rather than queueing stale ones.
        try
        {
            byte[] bytes = Encoding.UTF8.GetBytes(json);
            await client.Socket.SendAsync(new ArraySegment<byte>(bytes), WebSocketMessageType.Text, true, token).ConfigureAwait(false);
        }
        catch
        {
            lock (_gate)
                _wsClients.Remove(client);
            try { client.Socket.Dispose(); } catch { }
        }
        finally
        {
            client.Gate.Release();
        }
    }

    private async Task CloseAllWebSocketsAsync(CancellationToken token)
    {
        List<BridgeWsClient> clients;
        lock (_gate)
        {
            clients = new List<BridgeWsClient>(_wsClients);
            _wsClients.Clear();
        }
        foreach (BridgeWsClient client in clients)
        {
            try
            {
                if (client.Socket.State == WebSocketState.Open)
                    await client.Socket.CloseAsync(WebSocketCloseStatus.NormalClosure, "plugin stopped", CancellationToken.None).ConfigureAwait(false);
            }
            catch { }
            client.Dispose();
        }
    }

    // ---------------------------------------------------------------- helpers

    private async Task<T> WithGameAsync<T>(Func<GameApi, Task<T>> work, CancellationToken token)
    {
        if (!_context.InSession)
            throw new InvalidOperationException("not connected to a server");
        GameApi game = _context.Game;
        return await work(game).WaitAsync(token).ConfigureAwait(false);
    }

    private async Task WithGameAsync(Func<GameApi, Task> work, CancellationToken token)
        => await WithGameAsync<object?>(async game =>
        {
            await work(game).ConfigureAwait(false);
            return null;
        }, token).ConfigureAwait(false);

    private static async Task LookAtBlockAsync(GameApi game, BlockPos pos, CancellationToken token)
    {
        try
        {
            await game.Movement.LookAtAsync(new Vec3d(pos.X + 0.5, pos.Y + 0.5, pos.Z + 0.5), token).ConfigureAwait(false);
        }
        catch
        {
            // Looking is best-effort; the dig/place action itself still runs.
        }
    }

    private async Task<JsonElement> ReadJsonBodyAsync(HttpListenerRequest req)
    {
        using var reader = new StreamReader(req.InputStream, Encoding.UTF8);
        string text = await reader.ReadToEndAsync().ConfigureAwait(false);
        if (string.IsNullOrWhiteSpace(text))
            return JsonDocument.Parse("{}").RootElement.Clone();
        using JsonDocument doc = JsonDocument.Parse(text);
        return doc.RootElement.Clone();
    }

    private bool IsAuthorized(HttpListenerRequest req)
    {
        string? token = req.Headers["X-Bridge-Token"];
        if (string.IsNullOrEmpty(token))
        {
            string? queryToken = req.QueryString["token"];
            if (!string.IsNullOrEmpty(queryToken))
                token = queryToken;
        }

        if (_settings.AuthToken.Length > 0)
            return string.Equals(token, _settings.AuthToken, StringComparison.Ordinal);

        if (_settings.AllowNonLoopback)
            return true;

        IPAddress? remote = req.RemoteEndPoint?.Address;
        return remote is not null && IPAddress.IsLoopback(remote);
    }

    private static Dictionary<string, object?> RoutingPayload(InputRouting routing)
    {
        string? message = null;
        string? status = null;
        try
        {
            status = routing.Result?.Status.ToString();
            message = routing.Result?.Message;
        }
        catch
        {
            // A null result simply leaves both fields unset.
        }
        return new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["ok"] = true,
            ["action"] = routing.Action.ToString(),
            ["status"] = status,
            ["message"] = string.IsNullOrEmpty(message) ? null : message,
        };
    }

    private Vec3d? TryGetPosition()
    {
        try
        {
            ISessionScope? session = _context.CurrentSession;
            return session?.State.Self.Position;
        }
        catch
        {
            return null;
        }
    }

    private double TryGetSelf(Func<Umpk.Client.State.SelfState, double> pick)
    {
        try
        {
            ISessionScope? session = _context.CurrentSession;
            return session is null ? 0 : pick(session.State.Self);
        }
        catch
        {
            return 0;
        }
    }

    private string? SafeUsername()
    {
        try
        {
            return _context.CurrentSession?.State.Self.Username;
        }
        catch
        {
            return null;
        }
    }

    private string SafeClientStatus()
    {
        try { return _context.Client.Status.ToString(); }
        catch { return "Unknown"; }
    }

    private static long Now()
        => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();

    private static double Round(double value, int digits)
        => Math.Round(value, digits, MidpointRounding.AwayFromZero);

    private static object? JsonPosition(Vec3d? position)
        => position is { } p
            ? new Dictionary<string, object?>(StringComparer.Ordinal)
            {
                ["x"] = Round(p.X, 2),
                ["y"] = Round(p.Y, 2),
                ["z"] = Round(p.Z, 2),
            }
            : null;

    private static object? JsonItem(ItemStackInfo? stack, int slot)
    {
        if (stack is null || stack.IsEmpty)
            return null;
        var enchants = stack.Enchantments?
            .Select(e => new Dictionary<string, object?>(StringComparer.Ordinal)
            {
                ["id"] = e.EnchantmentId,
                ["level"] = e.Level,
            })
            .ToArray();
        return new Dictionary<string, object?>(StringComparer.Ordinal)
        {
            ["slot"] = slot,
            ["item"] = stack.ItemId,
            ["count"] = stack.Count,
            ["name"] = stack.CustomName,
            ["damage"] = stack.Damage,
            ["max_damage"] = stack.MaxDamage,
            ["enchants"] = enchants is { Length: > 0 } ? enchants : null,
        };
    }

    private static Dictionary<string, object?> OkPayload()
        => new(StringComparer.Ordinal) { ["ok"] = true };

    private static Dictionary<string, object?> Fail(string error)
        => new(StringComparer.Ordinal) { ["ok"] = false, ["error"] = error };

    private static string ReadString(JsonElement body, string name)
        => body.TryGetProperty(name, out JsonElement el) && el.ValueKind is JsonValueKind.String
            ? el.GetString() ?? ""
            : "";

    private static int ReadInt(JsonElement body, string name, int fallback)
        => body.TryGetProperty(name, out JsonElement el) && el.ValueKind is JsonValueKind.Number
            ? el.GetInt32()
            : fallback;

    private static double ReadDouble(JsonElement body, string name, double fallback)
        => body.TryGetProperty(name, out JsonElement el) && el.ValueKind is JsonValueKind.Number
            ? el.GetDouble()
            : fallback;

    private static bool ReadBool(JsonElement body, string name, bool fallback)
    {
        if (!body.TryGetProperty(name, out JsonElement el))
            return fallback;
        return el.ValueKind switch
        {
            JsonValueKind.True => true,
            JsonValueKind.False => false,
            JsonValueKind.Number => el.GetDouble() != 0,
            _ => fallback,
        };
    }

    private static bool TryReadVec(JsonElement body, out double x, out double y, out double z)
    {
        x = y = z = 0;
        if (!body.TryGetProperty("x", out JsonElement xEl) || !body.TryGetProperty("y", out JsonElement yEl) || !body.TryGetProperty("z", out JsonElement zEl))
            return false;
        if (xEl.ValueKind is not JsonValueKind.Number || yEl.ValueKind is not JsonValueKind.Number || zEl.ValueKind is not JsonValueKind.Number)
            return false;
        x = xEl.GetDouble();
        y = yEl.GetDouble();
        z = zEl.GetDouble();
        return true;
    }

    private static bool TryReadBlock(JsonElement body, out BlockPos pos)
    {
        pos = default;
        if (!TryReadVec(body, out double x, out double y, out double z))
            return false;
        pos = new BlockPos((int)x, (int)y, (int)z);
        return true;
    }

    private static int ParseInt(string? text, int fallback)
        => int.TryParse(text, NumberStyles.Integer, CultureInfo.InvariantCulture, out int value) ? value : fallback;

    private static readonly JsonSerializerOptions JsonOpts = new()
    {
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
    };

    private sealed class ChatLine
    {
        public ChatLine(long ts, string kind, string? sender, string text)
        {
            Ts = ts;
            Kind = kind;
            Sender = sender;
            Text = text;
        }

        public long Ts { get; }
        public string Kind { get; }
        public string? Sender { get; }
        public string Text { get; }
    }

    private sealed class BridgeWsClient : IDisposable
    {
        public BridgeWsClient(WebSocket socket)
        {
            Socket = socket;
            Gate = new SemaphoreSlim(1, 1);
        }

        public WebSocket Socket { get; }
        public SemaphoreSlim Gate { get; }

        public void Dispose()
        {
            Gate.Dispose();
        }
    }
}

public sealed class BridgeSettings : IValidatablePluginSettings
{
    public int Port { get; set; } = 8765;

    public string BindHost { get; set; } = "127.0.0.1";

    public string AuthToken { get; set; } = string.Empty;

    public int MaxLogLines { get; set; } = 300;

    public int StatusIntervalMs { get; set; } = 1000;

    public bool AllowNonLoopback { get; set; }

    public void Validate()
    {
        Port = Math.Clamp(Port, 1, 65535);
        MaxLogLines = Math.Clamp(MaxLogLines, 10, 5000);
        StatusIntervalMs = Math.Clamp(StatusIntervalMs, 250, 60000);
        if (string.IsNullOrWhiteSpace(BindHost))
            BindHost = "127.0.0.1";
        BindHost = BindHost.Trim();
        AuthToken ??= string.Empty;
    }
}
