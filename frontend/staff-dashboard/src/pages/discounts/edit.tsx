import { useForm, Edit } from "@refinedev/antd";
import { Form, Input, InputNumber, Select } from "antd";
import { apiErrorNotification } from "components/b2b/constants";
import { DiscountForm } from "components/discounts/discounts";

import { IDiscount } from "interfaces";


export const DiscountEdit = () => {
    const { formProps, saveButtonProps, query } = useForm<IDiscount>({
        errorNotification: apiErrorNotification("Could not save the discount"),
    });
    const discount_type = query?.data?.data.discount_type

    return (
        <div>
            <Edit saveButtonProps={saveButtonProps}>
                <DiscountForm formProps={formProps}></DiscountForm>
            </Edit>
        </div>
    );
};
