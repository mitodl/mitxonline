// @flow

// Cart types

// Purchasable object can be one of a few things.
export type Product = {
  id: number,
  price: number,
  description: string,
  purchasable_object: any,
  is_active: boolean,
  product_flexible_price?: Discount
}

export type BasketItem = {
  basket: number,
  product: Product,
  id: number
}

export type CartItem = {
  id: number,
  user: number,
  basket_items: Array<BasketItem>
}

export type Discount = {
  id: number,
  amount: number,
  discount_code: string,
  discount_type: string,
  payment_type: string
}

export type Refund = {
  amount: number,
  date: any
}

export type Tax = {
  tax_rate_name: string,
  rate: string,
  tax_amount: string
}
