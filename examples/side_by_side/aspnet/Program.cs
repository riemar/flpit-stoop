// The orders API on ASP.NET Core minimal APIs. Same API as ../stoop_app.py and ../fastapi_app.py.
//
//     dotnet run --project examples/side_by_side/aspnet -- --urls http://127.0.0.1:8000
using System.Collections.Concurrent;
using System.ComponentModel.DataAnnotations;
using System.Diagnostics;
using System.Threading;

var builder = WebApplication.CreateBuilder(args);
builder.Services.AddSingleton<OrderStore>();
builder.Services.AddSingleton<PriceList>();
builder.Services.AddValidation();
builder.Services.AddProblemDetails();
builder.Logging.ClearProviders();

var app = builder.Build();

app.Use(async (context, next) =>
{
    var started = Stopwatch.GetTimestamp();
    context.Response.OnStarting(() =>
    {
        context.Response.Headers["x-elapsed-ms"] = Stopwatch.GetElapsedTime(started).TotalMilliseconds.ToString("F1");
        return Task.CompletedTask;
    });
    await next(context);
});

app.MapGet("/orders", (OrderStore store, string? status, int limit = 10) =>
    store.All().Where(o => status is null || o.Status == status).OrderBy(o => o.Id).Take(limit).ToList());

app.MapGet("/orders/{orderId:int}", (int orderId, OrderStore store) =>
    store.Get(orderId) is { } order
        ? Results.Ok(order)
        : Results.Problem(statusCode: 404, detail: $"order {orderId} not found"));

app.MapPost("/orders", (NewOrder newOrder, OrderStore store) =>
{
    var order = store.Add(newOrder);
    return Results.Created($"/orders/{order.Id}", order);
});

app.MapGet("/orders/{orderId:int}/total",
    async (int orderId, OrderStore store, PriceList prices, CancellationToken token) =>
    {
        if (store.Get(orderId) is not { } order)
            return Results.Problem(statusCode: 404, detail: $"order {orderId} not found");
        await Task.Delay(20, token);  // stands in for a call to a pricing service; cancelled if the client leaves
        return Results.Ok(new { id = order.Id, total = order.Lines.Sum(l => l.Quantity * prices.Price(l.Sku)) });
    });

app.Run();

public record Line(string Sku, [property: Range(1, int.MaxValue)] int Quantity);

public record NewOrder([property: MinLength(1)] string Customer, [property: MinLength(1)] List<Line> Lines);

public record Order(int Id, string Customer, string Status, List<Line> Lines);

public sealed class OrderStore
{
    int _lastId;
    readonly ConcurrentDictionary<int, Order> _orders = new();

    public Order Add(NewOrder newOrder)
    {
        var order = new Order(Interlocked.Increment(ref _lastId), newOrder.Customer, "open", newOrder.Lines);
        _orders[order.Id] = order;
        return order;
    }

    public Order? Get(int id) => _orders.GetValueOrDefault(id);

    public IEnumerable<Order> All() => _orders.Values;
}

public sealed class PriceList
{
    static readonly Dictionary<string, double> Prices = new() { ["apple"] = 0.5, ["pear"] = 0.75, ["plum"] = 0.25 };

    public double Price(string sku) => Prices.GetValueOrDefault(sku, 1.0);
}
