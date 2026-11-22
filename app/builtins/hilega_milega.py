indicator("Hilega Milega", overlay=False, precision=2)
# Hilega Milega (idea by Nitish Kumar / NK Stock Talk; public TradingView descriptions):
#   RSI(9) of close, EMA(3) of RSI = "price strength", WMA(21) of RSI = "volume strength" (a smoothed RSI, not real volume).
#   Bullish context: RSI and EMA above WMA (and above 50). Bearish: both below WMA (and below 50).
# Causal (closed-bar values never change); the last bar is provisional until it closes. Crosses are shown as dots, not BUY/SELL.
rsi_len = input("RSI Length", 9, min=2, tooltip="RSI period (original: 9).")
ema_len = input("Price Strength EMA", 3, min=1, tooltip="EMA of RSI = price strength (original: 3).")
wma_len = input("Volume Strength WMA", 21, min=2, tooltip="WMA of RSI = 'volume strength' in the original. It is a smoothed RSI, not traded volume.")
use50 = input("Require RSI vs 50", True, tooltip="Bullish colour only when RSI is also above 50 (bearish: below 50).")
show_x = input("Show Cross Dots", True, tooltip="Dot where RSI and EMA cross the WMA together (green up, red down).")
c_rsi = input("RSI Color", "#787b86")
c_ema = input("Bullish Color", "#089981")
c_wma = input("Volume Strength (WMA) / Bearish Color", "#f23645")

r = rsi(close, rsi_len)
e = ema(r, ema_len)
w = wma(r, wma_len)
bull = (r > w) & (e > w) & ((r > 50) | (not use50))
bear = (r < w) & (e < w) & ((r < 50) | (not use50))
plot(r, "RSI", color=c_rsi, linewidth=1)
plot(w, "Volume Strength (WMA 21)", color=c_wma, linewidth=2)
hline(50, "50", "#787b86", "dashed")
hline(70, "70", "#b2b5be", "dotted")
hline(30, "30", "#b2b5be", "dotted")
if show_x:
    up = crossover(r, w) & (e > w) | crossover(e, w) & (r > w)
    dn = crossunder(r, w) & (e < w) | crossunder(e, w) & (r < w)
    plot(w.where(up), "Cross Up", color="#089981", style="circles", linewidth=4)
    plot(w.where(dn), "Cross Down", color="#f23645", style="circles", linewidth=4)
# Price-strength line coloured by state: green = bullish (RSI & EMA above WMA), red = bearish, grey = mixed
plot(e, "Price Strength (EMA 3)", color=np.where(bull, c_ema, np.where(bear, c_wma, "#9598a1")), linewidth=2)
