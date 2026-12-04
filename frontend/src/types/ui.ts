import type { Account, AccountDetailPosition } from "./api";

// 页面表格只描述展示列，不把接口类型变成任意字典。
export interface TableColumn {
  key: string;
  label: string;
  numeric?: boolean;
  width?: string;
  mobileWide?: boolean;
}

export type PositionAction = "close" | "tp-sl";
export type PositionActionAccount = Pick<Account, "id" | "name" | "environment">;
export type PositionActionTarget = Pick<AccountDetailPosition, "instId" | "symbol" | "posSide" | "qty" | "curPx" | "avgPx"> & {
  ownership?: AccountDetailPosition["ownership"];
};
