// ASP.NET Core minimal API with the routes of bench/apps.py, each the idiomatic way: Kestrel, default JSON
// serializer, logging off (the Python servers run without access logs too).
using System.Collections.Concurrent;
using System.Net.Sockets;
using System.Text;

var builder = WebApplication.CreateBuilder(args);
builder.Logging.ClearProviders();
var app = builder.Build();

app.MapGet("/plaintext", () => "Hello, World!");

app.MapGet("/json", () => new Message(1, "Hello, World!"));

// One real suspension, like Task.yield_now() in flpit-stoop and asyncio.sleep(0) in FastAPI: the
// continuation is queued to the thread pool and resumed from there.
app.MapGet("/async", async () =>
{
    await Task.Yield();
    return new Message(1, "Hello, World!");
});

app.MapGet("/items/{itemId:int}", (int itemId, string q = "", int limit = 10) =>
    new Message(itemId, string.Concat(Enumerable.Repeat(q, limit))));

// /redis/sync and /redis/async: one PING to Redis per request over pooled connections, spoken by hand as
// in bench/apps.py. The sync route blocks a thread-pool thread; the async one awaits the socket.
var redis = new RedisPing(Environment.GetEnvironmentVariable("BENCH_REDIS") ?? "127.0.0.1:6379");
app.MapGet("/redis/sync", () => new Message(1, redis.PingSync() ? "PONG" : "?"));
app.MapGet("/redis/async", async () => new Message(1, await redis.PingAsync() ? "PONG" : "?"));

app.Run();

record Message(int MessageId, string Text);

sealed class RedisPing(string address)
{
    static readonly byte[] Ping = "PING\r\n"u8.ToArray();
    static readonly byte[] Pong = "+PONG\r\n"u8.ToArray();
    readonly ConcurrentBag<Socket> _idle = [];

    Socket Rent()
    {
        if (_idle.TryTake(out var socket))
            return socket;
        var separator = address.LastIndexOf(':');
        socket = new Socket(SocketType.Stream, ProtocolType.Tcp) { NoDelay = true };
        socket.Connect(address[..separator], int.Parse(address[(separator + 1)..]));
        return socket;
    }

    public bool PingSync()
    {
        var socket = Rent();
        socket.Send(Ping);
        Span<byte> buffer = stackalloc byte[64];
        var length = 0;
        while (length < 2 || buffer[length - 2] != '\r' || buffer[length - 1] != '\n')
        {
            var read = socket.Receive(buffer[length..]);
            if (read == 0)
                throw new IOException("Redis closed the connection");
            length += read;
        }
        _idle.Add(socket);
        return buffer[..length].SequenceEqual(Pong);
    }

    public async Task<bool> PingAsync()
    {
        var socket = Rent();
        await socket.SendAsync(Ping);
        var buffer = new byte[64];
        var length = 0;
        while (length < 2 || buffer[length - 2] != '\r' || buffer[length - 1] != '\n')
        {
            var read = await socket.ReceiveAsync(buffer.AsMemory(length));
            if (read == 0)
                throw new IOException("Redis closed the connection");
            length += read;
        }
        _idle.Add(socket);
        return buffer.AsSpan(0, length).SequenceEqual(Pong);
    }
}
