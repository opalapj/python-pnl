import os

import holidays as hd
import numpy as np
import pandas as pd


pd.options.display.width = None
pd.options.mode.copy_on_write = True

COUNTRY = "PL"
TIME_ZONE = "Europe/Warsaw"
TRANSACTIONS_COLUMNS_MAPPING = {
    "@rodzaj_transakcji@": "type",
    "@kierunek@": "trade",
    "@data_zawarcia@": "trade_date",
    "@nazwa_produktu@": "contract",
    "@wolumen@": "volume",
    "@cena@": "price",
    "@data_początku_realizacji@": "real_date_beg",
    "@data_konca_realizacji@": "real_date_end",
    "@kod_transakcji_z_profilem@": "profile_id",
}
TRANSACTIONS_DATES_COLUMNS = [
    "@data_zawarcia@",
    "@data_początku_realizacji@",
    "@data_konca_realizacji@",
]
PROFILES_COLUMNS_MAPPING = {
    "Data :": "date",
    "Energia/Cena": "volume/price",
    "Kod transakcji z profilem": "profile_id",
}


class TradeBook:
    def __init__(self, excel):
        self.excel = excel
        self.transactions = self._parse_transactions()
        self.type = self._get_transactions_type()
        self.standard_transactions = (
            None if self.type == "nonstandard" else self._group_standard_transactions()
        )
        self.profiles = None if self.type == "standard" else self._parse_profiles()
        self.nonstandard_transactions = (
            None if self.type == "standard" else self._group_nonstandard_transactions()
        )
        self._trading_hours = self._extract_trading_hours()
        self.valuation = None

    def _parse_transactions(self):
        df = pd.read_excel(
            io=self.excel,
            sheet_name="Transakcje",
            usecols=list(TRANSACTIONS_COLUMNS_MAPPING),
            parse_dates=TRANSACTIONS_DATES_COLUMNS,
        )
        df = df.rename(columns=TRANSACTIONS_COLUMNS_MAPPING)
        df = df.loc[df["volume"] != 0]
        df.loc[df["trade"] == "SPRZEDAŻ", ["trade"]] = "sell"
        df.loc[df["trade"] == "ZAKUP", ["trade"]] = "buy"
        df["real_date_beg"] = (
            df["real_date_beg"]
            .dt.to_period("D")
            .dt.start_time.dt.tz_localize(TIME_ZONE)
        )
        df["real_date_end"] = (
            df["real_date_end"].dt.to_period("D").dt.end_time.dt.tz_localize(TIME_ZONE)
        )
        return df

    def _get_transactions_type(self):
        types = self.transactions["type"].unique()
        if types.size == 1:
            if types == "Produkt standardowy":
                return "standard"
            else:
                return "nonstandard"
        else:
            return "mixed"

    def _parse_profiles(self):
        df = pd.read_excel(
            io=self.excel,
            sheet_name="Profile",
        )
        df = df.rename(columns=PROFILES_COLUMNS_MAPPING)
        df = df.set_index(list(PROFILES_COLUMNS_MAPPING.values()))
        df = df.rename_axis(columns="hour")
        df = df.stack()
        df = df.unstack(1)
        df = df.reset_index()
        df = df.rename(columns={"C": "price", "E": "volume"})
        df.loc[df["hour"] == "2a", ["hour"]] = 3
        df["datetime"] = df["date"] + pd.to_timedelta(df["hour"].sub(1), unit="h")
        df = df.sort_values(["profile_id", "datetime"])
        df["datetime"] = df["datetime"].dt.tz_localize(
            TIME_ZONE, ambiguous="infer", nonexistent=pd.Timedelta(-1, "h")
        )
        df = df.loc[df["volume"] != 0]
        df["volume"] = df["volume"].abs()
        return df

    def _group_standard_transactions(self):
        df = self.transactions.loc[
            self.transactions["type"] == "Produkt standardowy"
        ].copy()
        df["class"] = df["contract"].str.partition("_")[0]
        return df

    def _group_nonstandard_transactions(self):
        df = self.transactions.loc[self.transactions["type"] == "Niestandardowa"].copy()
        df = self.profiles.merge(
            df[["profile_id", "trade", "trade_date"]], how="left", on="profile_id"
        )
        return df

    def _extract_trading_hours(self):
        hours_beg = self.transactions["real_date_beg"].min()
        hours_end = self.transactions["real_date_end"].max()
        hours_idx = pd.date_range(
            hours_beg, hours_end, freq="h", tz=TIME_ZONE, name="datetime"
        )
        hours = pd.DataFrame(index=hours_idx)
        hours["date"] = hours.index.date
        hdays = hd.country_holidays(COUNTRY, years=hours.index.year.unique())
        mask_hdays = hours["date"].isin(hdays)
        # Holiday treated as Sunday.
        hours["day"] = np.where(mask_hdays, 7, hours.index.dayofweek + 1)
        hours["hour"] = hours.index.hour + 1
        hours["peak"] = ~hours["day"].isin([6, 7]) & hours["hour"].between(8, 22)
        hours = hours.reset_index()
        return hours

    def _extract_hourly_stack_for_standard_transactions(self, hour):
        mask_real_date_beg = (
            self.standard_transactions["real_date_beg"] <= hour.datetime
        )
        mask_real_date_end = (
            self.standard_transactions["real_date_end"] >= hour.datetime
        )
        mask_class = (
            hour.peak if hour.peak else self.standard_transactions["class"] == "BASE"
        )
        mask = mask_real_date_beg & mask_real_date_end & mask_class
        std_group = self.standard_transactions.loc[mask]
        return std_group

    def _extract_hourly_stack_for_nonstandard_transactions(self, hour):
        mask = self.nonstandard_transactions["datetime"] == hour.datetime
        nstd_group = self.nonstandard_transactions.loc[mask]
        return nstd_group

    def _extract_hourly_stack_for_mixed_transactions(self, hour):
        std = self._extract_hourly_stack_for_standard_transactions(hour)
        nstd = self._extract_hourly_stack_for_nonstandard_transactions(hour)
        return pd.concat([std, nstd])

    def _define_hourly_stack_extractor(self):
        if self.type == "standard":
            return self._extract_hourly_stack_for_standard_transactions
        elif self.type == "nonstandard":
            return self._extract_hourly_stack_for_nonstandard_transactions
        else:
            return self._extract_hourly_stack_for_mixed_transactions

    @classmethod
    def _define_valuator(cls, method):
        if method == "fifo":
            return cls.valuate_fifo
        elif method == "lifo":
            return cls.valuate_lifo
        else:
            return cls.valuate_average

    @staticmethod
    def valuate_stack(stack, reindex=False):
        stack["value"] = stack["volume"].mul(stack["price"])
        summary = stack.groupby("trade")[["value", "volume"]].sum()
        summary["price"] = summary["value"].div(summary["volume"])
        if reindex:
            summary = summary.reindex(pd.Index(["buy", "sell"]))
        return summary

    @classmethod
    def valuate_average(cls, stack):
        full_sum = cls.valuate_stack(stack)
        close_sum = full_sum.copy()
        open_sum = full_sum.copy()
        close_sum["volume"] = close_sum["volume"].min()
        close_sum["value"] = close_sum["volume"].mul(close_sum["price"])
        open_sum["volume"] = open_sum["volume"] - open_sum["volume"].min()
        open_sum = open_sum[open_sum["volume"] != 0]
        open_sum["value"] = open_sum["volume"].mul(open_sum["price"])
        return full_sum, close_sum, open_sum

    @classmethod
    def valuate_fifo(cls, stack):
        return cls._common(stack, True)

    @classmethod
    def valuate_lifo(cls, stack):
        return cls._common(stack, False)

    @classmethod
    def _common(cls, stack, order):
        full_sum = cls.valuate_stack(stack)
        sells = stack[stack["trade"] == "sell"]
        sells = sells.sort_values("trade_date", ascending=True)
        buys = stack[stack["trade"] == "buy"]
        buys = buys.sort_values("trade_date", ascending=order)
        if full_sum.at["buy", "volume"] > full_sum.at["sell", "volume"]:
            stack_close = sells
            stack_open = buys
        else:
            stack_close = buys
            stack_open = sells
        vol_close = stack_close["volume"].sum()
        stack_open["cum_vol"] = stack_open["volume"].cumsum()
        mask_stack_open = stack_open["cum_vol"] <= vol_close
        stack_close_fill = stack_open[mask_stack_open].copy()
        stack_open = stack_open[~mask_stack_open].copy()
        if stack_close_fill["volume"].sum() < vol_close:
            stack_open = stack_open.reset_index(drop=True)
            vol_lack = vol_close - stack_close_fill["volume"].sum()
            remain_vol = stack_open.at[0, "volume"] - vol_lack
            stack_open.at[0, "volume"] = remain_vol
            stack_close_lack = stack_open.loc[[0]].copy()
            stack_close_lack.at[0, "volume"] = vol_lack
            stack_close_fill = pd.concat([stack_close_fill, stack_close_lack])
        stack_close = pd.concat([stack_close, stack_close_fill])
        close_sum = cls.valuate_stack(stack_close)
        open_sum = cls.valuate_stack(stack_open)
        return full_sum, close_sum, open_sum

    def valuate(self, method, forward_curve):
        extract_hourly_stack = self._define_hourly_stack_extractor()
        valuate_stack = self._define_valuator(method)
        df = pd.DataFrame()
        total = self._trading_hours.shape[0]
        for hour in self._trading_hours.itertuples():
            stack = extract_hourly_stack(hour)
            if not stack.empty:
                trades = stack["trade"].nunique()
                if trades == 1:
                    full_sum = self.valuate_stack(stack, reindex=True)
                    close_sum = pd.DataFrame().reindex_like(full_sum)
                    open_sum = full_sum
                else:
                    cum_vol = stack.groupby("trade")["volume"].sum()
                    if cum_vol.at["buy"] == cum_vol.at["sell"]:
                        full_sum = self.valuate_stack(stack)
                        close_sum = full_sum
                        open_sum = pd.DataFrame().reindex_like(full_sum)
                    else:
                        full_sum, close_sum, open_sum = valuate_stack(stack)
                row = pd.concat(
                    [full_sum, close_sum, open_sum],
                    axis=1,
                    keys=["full", "close", "open"],
                )
                row = row.unstack()
                row = row.to_frame(hour.datetime).T
                df = pd.concat([df, row])
            progress_bar(hour.Index + 1, total)
        df = df.swaplevel(1, 2, axis=1)
        level_order = {
            0: ["full", "close", "open"],
            1: ["buy", "sell"],
            2: ["volume", "price", "value"],
        }
        levels = list()
        for level, order in level_order.items():
            idx = pd.CategoricalIndex(
                df.columns.levels[level].values, categories=order, ordered=True
            )
            levels.append(idx)
        df.columns = df.columns.set_levels(levels)
        df = df.sort_index(axis=1)
        fc = pd.read_pickle(forward_curve)
        df[("clear", "", "volume")] = df[("open", "buy", "volume")].add(
            df[("open", "sell", "volume")], fill_value=0
        )
        df[("clear", "", "price")] = fc["yhat_opt"]
        df[("clear", "", "value")] = (
            df[("clear", "", "volume")] * df[("clear", "", "price")]
        )
        df[("margin", "", "close")] = (
            df[("close", "sell", "value")] - df[("close", "buy", "value")]
        )
        mask_long = df[("open", "buy", "volume")].notna()
        df.loc[mask_long, ("margin", "", "open")] = (
            df[("clear", "", "value")] - df[("open", "buy", "value")]
        )
        mask_short = df[("open", "sell", "volume")].notna()
        df.loc[mask_short, ("margin", "", "open")] = (
            df[("open", "sell", "value")] - df[("clear", "", "value")]
        )
        self.valuation = df

    def calculate_pnl(self):
        mask_long = self.valuation[("open", "buy", "volume")].notna()
        mask_short = self.valuation[("open", "sell", "volume")].notna()
        df = pd.DataFrame(
            data=[
                self.valuation[("margin", "", "close")].sum().round(2),
                self.valuation.loc[mask_short, ("margin", "", "open")].sum().round(2),
                self.valuation.loc[mask_long, ("margin", "", "open")].sum().round(2),
                self.valuation["margin"].sum().sum().round(2),
            ],
            index=["close", "short", "long", "result"],
            columns=["margin"],
        )
        df = df.map(lambda x: "{:>15_.2f}".format(x).replace("_", " "))
        print(df)
        return df


def progress_bar(iteration, total, bar_length=10):
    progress = iteration / total
    sign_length = int((progress * bar_length) // 1)
    space_length = bar_length - sign_length
    signs = "|" * sign_length
    spaces = " " * space_length
    bar = signs + spaces
    progress_perc = int(progress * 100)
    end = "\n" if iteration == total else ""
    print("\rProgress: [{}] {}%".format(bar, progress_perc), end=end)


def main():
    trade_book = TradeBook(excel=os.getenv("TRADE_BOOK"))
    trade_book.valuate(method="average", forward_curve=os.getenv("FORWARD_CURVE"))
    trade_book.calculate_pnl()


if __name__ == "__main__":
    main()
